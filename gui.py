"""Графический запуск ЕЦЗ: настройки, актуальный каталог, готовые товары и журнал."""
import argparse
import copy
import csv
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path
import tkinter as tk
from tkinter import ttk,filedialog,messagebox

from app_config import BASE_DIR,DEFAULT_CONFIG_PATH,DEFAULTS,TIMING_FIELDS,load_config,save_config,validate_config,resolve_path
from catalog_match import read_catalog
from moysklad_catalog import resolve_token,CatalogSyncError
from browser_embed import BrowserHost,prepare_dpi_awareness
from gui_logging import setup_gui_logging,install_exception_hooks,close_gui_logging
from gui_events import parse_event

log=logging.getLogger('ecz.gui')

STATUS={
    'already_generated':'Уже готово','ready':'К генерации','no_photo':'Нет фото',
    'ambiguous_photo':'Несколько фото','ambiguous_name':'Неоднозначное имя',
    'ok':'Сохранено','short':'Неполный результат','error':'Ошибка','no_browser':'Чат не открыт',
    'timeout':'Таймаут','conversation_limit':'Лимит обсуждения','chat_identity_error':'Ошибка адреса чата',
    'send_not_confirmed':'Отправка не подтверждена','stopped':'Остановлено',
}


class ScrollFrame(ttk.Frame):
    def __init__(self,parent):
        super().__init__(parent)
        canvas=tk.Canvas(self,highlightthickness=0,background='#f5f7f8')
        self.canvas=canvas
        bar=ttk.Scrollbar(self,orient='vertical',command=canvas.yview)
        self.body=ttk.Frame(canvas,padding=14)
        self.window=canvas.create_window((0,0),window=self.body,anchor='nw')
        self.body.bind('<Configure>',lambda event:canvas.configure(scrollregion=canvas.bbox('all')))
        canvas.bind('<Configure>',lambda event:canvas.itemconfigure(self.window,width=event.width))
        canvas.configure(yscrollcommand=bar.set);canvas.pack(side='left',fill='both',expand=True);bar.pack(side='right',fill='y')
        def wheel(event):
            if canvas.winfo_exists():canvas.yview_scroll(-int(event.delta/120) if event.delta else 0,'units')
        canvas.bind('<MouseWheel>',wheel)
        self.body.bind('<MouseWheel>',wheel)

    def bind_scrolling(self):
        def wheel(event):
            units=-1 if getattr(event,'num',0)==4 else (1 if getattr(event,'num',0)==5 else -int(event.delta/120))
            self.canvas.yview_scroll(units,'units');return 'break'
        def visit(widget):
            widget.bind('<MouseWheel>',wheel);widget.bind('<Button-4>',wheel);widget.bind('<Button-5>',wheel)
            for child in widget.winfo_children():visit(child)
        visit(self.body)


class EczApp(tk.Tk):
    def __init__(self,config_path=DEFAULT_CONFIG_PATH,events=None,gui_log_path=None):
        super().__init__()
        self.title('ЕЦЗ · Карточки товаров')
        self.geometry('1320x900');self.minsize(1080,740)
        self.config_path=Path(config_path)
        self.config=load_config(self.config_path)
        self.process=None;self.events=events if events is not None else queue.Queue();self.rows=[];self.action='';self.closing=False
        self.gui_log_path=Path(gui_log_path) if gui_log_path else setup_gui_logging(self.events,BASE_DIR/'logs')
        self.run_log_path=None;self.session='';self.log_views=[]
        self.browser_host=None;self.browser_pid=None;self._embed_job=None;self._embed_started=0
        if os.name=='nt':
            try:self.browser_host=BrowserHost()
            except OSError:log.exception('Встраивание Chrome недоступно; будет использовано отдельное окно')
        self.embed_browser=tk.BooleanVar(value=self.config['interface']['embed_browser'])
        self.auto_scroll_log=tk.BooleanVar(value=self.config['interface']['auto_scroll_log'])
        self.stop_path=BASE_DIR/f'_stop_{os.getpid()}.request'
        self.active_config=copy.deepcopy(self.config)
        self.variables={};self.path_variables={};self.timing_variables={}
        self._style();self._build();self._set_values(self.config)
        self._bind_fields(self)
        self.settings_tab.bind_scrolling();self.timings_tab.bind_scrolling()
        self.protocol('WM_DELETE_WINDOW',self._close)
        self.report_callback_exception=self._callback_exception
        self.bind('<Control-q>',lambda event:self._close())
        self.after(150,self._drain)
        self.after(200,self._reload_report)
        log.info('Окно готово. Лог приложения: %s',self.gui_log_path)

    def _style(self):
        self.ui_font='Segoe UI' if os.name=='nt' else 'DejaVu Sans'
        self.code_font='Consolas' if os.name=='nt' else 'DejaVu Sans Mono'
        style=ttk.Style(self);style.theme_use('clam')
        self.configure(background='#f5f7f8')
        style.configure('.',font=(self.ui_font,10),background='#f5f7f8',foreground='#193438')
        style.configure('TNotebook.Tab',padding=(14,9))
        style.configure('TButton',padding=(12,8))
        style.configure('Primary.TButton',background='#087c7d',foreground='white',font=(self.ui_font,10,'bold'))
        style.map('Primary.TButton',background=[('active','#066768'),('disabled','#91b7b7')])
        style.configure('Treeview',rowheight=29,fieldbackground='white',background='white')
        style.configure('Treeview.Heading',font=(self.ui_font,10,'bold'),padding=7)
        style.configure('Header.TLabel',font=(self.ui_font,23,'bold'),background='#123c42',foreground='white')
        style.configure('Subheader.TLabel',font=(self.ui_font,10),background='#123c42',foreground='#c3dadd')
        style.configure('Help.TLabel',foreground='#586e73',font=(self.ui_font,9))
        style.configure('Summary.TLabel',font=(self.ui_font,11,'bold'))

    def _bind_fields(self,parent):
        for widget in parent.winfo_children():
            if isinstance(widget,ttk.Entry):
                def select_all(event,field=widget):
                    field.selection_range(0,'end');field.icursor('end');return 'break'
                widget.bind('<Control-a>',select_all)
            self._bind_fields(widget)

    def _build(self):
        header=tk.Frame(self,background='#123c42',padx=22,pady=16);header.pack(fill='x')
        ttk.Label(header,text='Карточки товаров',style='Header.TLabel').pack(anchor='w')
        ttk.Label(header,text='Актуальный каталог · отдельный чат на товар · готовые позиции пропускаются',style='Subheader.TLabel').pack(anchor='w',pady=(4,0))
        actions=ttk.Frame(self,padding=(16,12));actions.pack(fill='x')
        self.start_button=ttk.Button(actions,text='▶  Запустить',style='Primary.TButton',command=lambda:self._start('run'));self.start_button.pack(side='left')
        self.check_button=ttk.Button(actions,text='Проверить очередь',command=lambda:self._start('check'));self.check_button.pack(side='left',padx=8)
        self.sync_button=ttk.Button(actions,text='Обновить каталог',command=lambda:self._start('sync'));self.sync_button.pack(side='left')
        self.browser_check_button=ttk.Button(actions,text='Проверить браузер',command=lambda:self._start('check_browser'));self.browser_check_button.pack(side='left',padx=8)
        ttk.Button(actions,text='Сохранить настройки',command=self._save).pack(side='right')
        self.tabs=ttk.Notebook(self)
        self.workspace_tab=ttk.Frame(self.tabs,padding=8)
        self.queue_tab=ttk.Frame(self.tabs,padding=12)
        self.settings_tab=ScrollFrame(self.tabs);self.sections_tab=ttk.Frame(self.tabs,padding=16)
        self.timings_tab=ScrollFrame(self.tabs);self.api_tab=ttk.Frame(self.tabs,padding=18);self.log_tab=ttk.Frame(self.tabs,padding=10)
        for frame,title in [(self.workspace_tab,'Браузер и журнал'),(self.queue_tab,'Товары и готовность'),(self.settings_tab,'Параметры'),(self.sections_tab,'Разделы'),
                            (self.timings_tab,'Ожидания и попытки'),(self.api_tab,'МойСклад'),(self.log_tab,'Журнал')]:self.tabs.add(frame,text=title)
        self._workspace_panel();self._queue_panel();self._settings_panel();self._sections_panel();self._timings_panel();self._api_panel();self._log_panel()
        bottom=ttk.Frame(self,padding=(16,12));bottom.pack(side='bottom',fill='x')
        self.status=tk.StringVar(value='Готово к запуску. Сначала проверьте очередь.')
        ttk.Label(bottom,textvariable=self.status).pack(anchor='w')
        self.progress=ttk.Progressbar(bottom,mode='determinate');self.progress.pack(fill='x',pady=(6,8))
        self.stop_button=ttk.Button(bottom,text='Остановить',state='disabled',command=self._stop);self.stop_button.pack(side='left')
        self.continue_button=ttk.Button(bottom,text='Продолжить после входа / ручной проверки',state='disabled',command=self._continue)
        self.continue_button.pack(side='left',padx=8)
        self.force_button=ttk.Button(bottom,text='Принудительно завершить',state='disabled',command=self._force);self.force_button.pack(side='right')
        # Сначала резервируем нижние кнопки; Notebook получает оставшуюся высоту.
        self.tabs.pack(fill='both',expand=True,padx=16)

    def _queue_panel(self):
        top=ttk.Frame(self.queue_tab);top.pack(fill='x')
        ttk.Label(top,text='Поиск').pack(side='left')
        self.search=tk.StringVar();ttk.Entry(top,textvariable=self.search,width=35).pack(side='left',padx=8)
        self.filter=tk.StringVar(value='Все')
        box=ttk.Combobox(top,textvariable=self.filter,state='readonly',width=23,values=['Все','Готовые','К генерации','Нет фото','Ошибки'])
        box.pack(side='left');box.bind('<<ComboboxSelected>>',lambda event:self._show_rows())
        self.search.trace_add('write',lambda *args:self._show_rows())
        ttk.Button(top,text='Открыть output',command=self._open_output).pack(side='right')
        self.summary=tk.StringVar(value='Нажмите «Проверить очередь»: будут сверены каталог, фото и папки output.')
        ttk.Label(self.queue_tab,textvariable=self.summary,style='Summary.TLabel',wraplength=1080).pack(anchor='w',pady=12)
        frame=ttk.Frame(self.queue_tab);frame.pack(fill='both',expand=True)
        cols=('name','status','saved','group','folder')
        self.tree=ttk.Treeview(frame,columns=cols,show='headings',selectmode='browse')
        for key,label,width in [('name','Товар',420),('status','Статус',155),('saved','Файлов',65),('group','Раздел',330),('folder','Папка результата',240)]:
            self.tree.heading(key,text=label);self.tree.column(key,width=width,minwidth=50,stretch=key=='name')
        vertical=ttk.Scrollbar(frame,orient='vertical',command=self.tree.yview);horizontal=ttk.Scrollbar(frame,orient='horizontal',command=self.tree.xview)
        self.tree.configure(yscrollcommand=vertical.set,xscrollcommand=horizontal.set)
        self.tree.grid(row=0,column=0,sticky='nsew');vertical.grid(row=0,column=1,sticky='ns');horizontal.grid(row=1,column=0,sticky='ew')
        frame.rowconfigure(0,weight=1);frame.columnconfigure(0,weight=1)
        self.tree.bind('<Double-1>',lambda event:self._open_selected())
        ttk.Label(self.queue_tab,text='Двойной щелчок открывает папку готового товара. Список готовых: output/_completed_products.csv.',style='Help.TLabel').pack(anchor='w',pady=(10,0))

    def _settings_panel(self):
        frame=self.settings_tab.body;frame.columnconfigure(1,weight=1)
        self.variables['variants']=tk.StringVar();self.variables['batch_limit']=tk.StringVar();self.variables['completed_min_images']=tk.StringVar()
        for row,key,label in [(0,'variants','Изображений в одном ответе'),(1,'batch_limit','Новых товаров за запуск (0 — все)'),(2,'completed_min_images','Минимум картинок для готовой позиции')]:
            ttk.Label(frame,text=label).grid(row=row,column=0,sticky='w',pady=8)
            ttk.Spinbox(frame,from_=0 if key=='batch_limit' else 1,to={'variants':100,'batch_limit':1000000,'completed_min_images':1000}[key],textvariable=self.variables[key],width=12).grid(row=row,column=1,sticky='w',padx=15)
        for row,key,label in [(3,'skip_completed','Пропускать уже готовые товары'),(4,'pause_before_send','Ручная проверка запроса перед каждой отправкой')]:
            self.variables[key]=tk.BooleanVar();ttk.Checkbutton(frame,text=label,variable=self.variables[key]).grid(row=row,column=0,columnspan=3,sticky='w',pady=6)
        ttk.Label(frame,text='Готовность определяется по изображениям в папке, а не их содержимому. Увеличение числа вариантов не запускает готовые товары повторно.',style='Help.TLabel',wraplength=950).grid(row=5,column=0,columnspan=3,sticky='w',pady=(5,15))
        names=[('catalog','Каталог Excel',False),('sources','Исходные фото',True),('output','Результаты output',True),('template','Макет карточки',False),('logo','Логотип ЕЦЗ',False),('profiles','Папка профилей браузера',True),('profile_name','Имя профиля',None)]
        for row,(key,label,directory) in enumerate(names,7):
            var=tk.StringVar();self.path_variables[key]=var
            ttk.Label(frame,text=label).grid(row=row,column=0,sticky='w',pady=7)
            ttk.Entry(frame,textvariable=var).grid(row=row,column=1,sticky='ew',padx=15)
            if directory is not None:ttk.Button(frame,text='Выбрать…',command=lambda k=key,d=directory:self._browse(k,d)).grid(row=row,column=2)

    def _sections_panel(self):
        ttk.Label(self.sections_tab,text='Полные пути разделов — по одному на строку. Вложенные группы включаются автоматически.',wraplength=1040).pack(anchor='w')
        ttk.Label(self.sections_tab,text='Пример: НЕ РАБОЧИЕ ТОВАРЫ/Корм для животных/FELIX',style='Help.TLabel').pack(anchor='w',pady=(5,12))
        self.sections=tk.Text(self.sections_tab,height=14,wrap='none',font=(self.ui_font,11),relief='flat',padx=10,pady=10)
        self.sections.pack(fill='both',expand=True)
        ttk.Button(self.sections_tab,text='Выбрать разделы из локального каталога…',command=self._choose_sections).pack(anchor='w',pady=12)
        ttk.Label(self.sections_tab,text='Для новых разделов сначала обновите каталог. Удерживайте Ctrl для выбора нескольких строк в дереве.',style='Help.TLabel').pack(anchor='w')

    def _timings_panel(self):
        frame=self.timings_tab.body
        ttk.Label(frame,text='Все значения времени — в секундах. Настройки сохраняются в config.json.',style='Summary.TLabel').grid(row=0,column=0,columnspan=3,sticky='w',pady=(0,10))
        ttk.Button(frame,text='Вернуть стандартные ожидания',command=self._reset_timings).grid(row=1,column=0,columnspan=3,sticky='w',pady=(0,15))
        for row,(name,(label,default,minimum,maximum,integer)) in enumerate(TIMING_FIELDS.items(),2):
            var=tk.StringVar();self.timing_variables[name]=var
            ttk.Label(frame,text=label).grid(row=row,column=0,sticky='w',pady=5)
            ttk.Spinbox(frame,textvariable=var,from_=minimum,to=maximum,increment=1 if integer or minimum>=1 else 0.1,width=13).grid(row=row,column=1,padx=18,sticky='w')
            ttk.Label(frame,text=f'По умолчанию: {default:g}',style='Help.TLabel').grid(row=row,column=2,sticky='w')

    def _api_panel(self):
        self.sync_before=tk.BooleanVar();self.include_archived=tk.BooleanVar();self.page_size=tk.StringVar()
        ttk.Checkbutton(self.api_tab,text='Обновлять catalog.xlsx из API перед каждой генерацией',variable=self.sync_before).pack(anchor='w',pady=8)
        ttk.Checkbutton(self.api_tab,text='Выгружать также архивные товары',variable=self.include_archived).pack(anchor='w',pady=8)
        line=ttk.Frame(self.api_tab);line.pack(fill='x',pady=15)
        ttk.Label(line,text='Товаров на странице API (1–1000)').pack(side='left')
        ttk.Spinbox(line,textvariable=self.page_size,from_=1,to=1000,width=10).pack(side='left',padx=15)
        ttk.Separator(self.api_tab).pack(fill='x',pady=12)
        ttk.Label(self.api_tab,text='Токен доступа МоегоСклада',style='Summary.TLabel').pack(anchor='w',pady=(8,6))
        self.token=tk.StringVar()
        ttk.Entry(self.api_tab,textvariable=self.token,show='●',width=75).pack(anchor='w',fill='x')
        try:self.token.set(resolve_token(BASE_DIR))
        except CatalogSyncError:pass
        ttk.Label(self.api_tab,text='Токен используется только в текущем окне и передаётся дочернему процессу через окружение. В config.json и журнал он не сохраняется.',style='Help.TLabel',wraplength=1050).pack(anchor='w',pady=12)
        ttk.Label(self.api_tab,text='Для постоянной настройки задайте MOYSKLAD_TOKEN в окружении Windows или в файле .env рядом со скриптом. Образец — .env.example.',wraplength=1050).pack(anchor='w',pady=6)
        ttk.Label(self.api_tab,text='API используется только для чтения товаров. Новый Excel записывается после полной успешной выгрузки; предыдущий каталог сохраняется как catalog.previous.xlsx.',wraplength=1050).pack(anchor='w',pady=12)
        ttk.Label(self.api_tab,text='«Проверить очередь» использует локальный каталог и не запускает браузер. При ошибке API генерация с устаревшим каталогом автоматически не начинается.',style='Help.TLabel',wraplength=1050).pack(anchor='w',pady=6)

    def _workspace_panel(self):
        controls=ttk.Frame(self.workspace_tab);controls.pack(fill='x',pady=(0,6))
        self.embed_check=ttk.Checkbutton(controls,text='Встраивать Chrome в окно',variable=self.embed_browser,command=self._toggle_embed)
        self.embed_check.pack(side='left')
        self.embed_button=ttk.Button(controls,text='Встроить сейчас',command=self._embed_now,state='disabled');self.embed_button.pack(side='left',padx=8)
        self.detach_button=ttk.Button(controls,text='Отдельное окно',command=self._separate_browser,state='disabled');self.detach_button.pack(side='left')
        self.fresh_browser_button=ttk.Button(controls,text='Проверить с чистым профилем',command=lambda:self._start('check_fresh_browser'))
        self.fresh_browser_button.pack(side='right')
        if self.browser_host is None:self.embed_check.configure(state='disabled')
        self.browser_status=tk.StringVar(value='Chrome появится после запуска генерации.' if self.browser_host else 'Chrome работает в отдельном окне. Встраивание доступно в Windows.')
        ttk.Label(self.workspace_tab,textvariable=self.browser_status,style='Help.TLabel').pack(anchor='w',pady=(0,6))
        self.workspace_split=ttk.Panedwindow(self.workspace_tab,orient='vertical');self.workspace_split.pack(fill='both',expand=True)
        browser_frame=ttk.Frame(self.workspace_split);log_frame=ttk.Frame(self.workspace_split)
        self.workspace_split.add(browser_frame,weight=4);self.workspace_split.add(log_frame,weight=2)
        self.browser_surface=tk.Frame(browser_frame,background='#142e36',height=340)
        self.browser_surface.pack(fill='both',expand=True)
        placeholder='Здесь будет окно Chrome' if self.browser_host else 'Chrome откроется в отдельном окне'
        self.browser_placeholder=tk.Label(self.browser_surface,text=placeholder+'\n\nПри проверке очереди и обновлении каталога браузер не запускается.',
                                         font=(self.ui_font,11),background='#142e36',foreground='#b7d1d6',justify='center')
        self.browser_placeholder.place(relx=.5,rely=.5,anchor='center')
        self.browser_surface.bind('<Configure>',lambda event:self._resize_browser())
        self._make_log_view(log_frame,compact=True)

    def _log_panel(self):
        self._make_log_view(self.log_tab)

    def _make_log_view(self,parent,compact=False):
        toolbar=ttk.Frame(parent);toolbar.pack(fill='x',pady=(5,5))
        ttk.Label(toolbar,text='Журнал работы',style='Summary.TLabel').pack(side='left',padx=(0,10))
        ttk.Checkbutton(toolbar,text='Автопрокрутка',variable=self.auto_scroll_log).pack(side='left')
        ttk.Button(toolbar,text='Папка логов',command=lambda:self._open_path(BASE_DIR/'logs')).pack(side='left',padx=6)
        ttk.Button(toolbar,text='Лог GUI',command=lambda:self._open_path(self.gui_log_path)).pack(side='left')
        run_button=ttk.Button(toolbar,text='Лог запуска',command=self._open_run_log,state='disabled');run_button.pack(side='left',padx=6)
        if not hasattr(self,'run_log_buttons'):self.run_log_buttons=[]
        self.run_log_buttons.append(run_button)
        ttk.Button(toolbar,text='Скопировать',command=self._copy_log).pack(side='right')
        ttk.Button(toolbar,text='Очистить экран',command=self._clear_log).pack(side='right',padx=6)
        if not compact:
            ttk.Label(parent,text=f'Полная запись приложения: {self.gui_log_path}',style='Help.TLabel',wraplength=1150).pack(anchor='w',pady=(0,6))
        body=ttk.Frame(parent);body.pack(fill='both',expand=True)
        view=tk.Text(body,height=8 if compact else 20,wrap='word',background='#132c34',foreground='#d5ecec',insertbackground='white',font=(self.code_font,10),relief='flat',padx=12,pady=10,state='disabled')
        view.tag_configure('warning',foreground='#ffd38a');view.tag_configure('error',foreground='#ff9d9d')
        bar=ttk.Scrollbar(body,command=view.yview);view.configure(yscrollcommand=bar.set)
        view.pack(side='left',fill='both',expand=True);bar.pack(side='right',fill='y')
        self.log_views.append(view)

    def _append_log(self,line):
        tag='error' if re.search(r'\|\s*(ERROR|CRITICAL)\s*\|',line) or 'Traceback (' in line else ('warning' if re.search(r'\|\s*WARNING\s*\|',line) else '')
        for view in self.log_views:
            view.configure(state='normal');view.insert('end',line,tag)
            if int(view.index('end-1c').split('.')[0])>8000:view.delete('1.0','1000.0')
            if self.auto_scroll_log.get():view.see('end')
            view.configure(state='disabled')

    def _copy_log(self):
        if self.log_views:self.clipboard_clear();self.clipboard_append(self.log_views[0].get('1.0','end-1c'))

    def _clear_log(self):
        for view in self.log_views:view.configure(state='normal');view.delete('1.0','end');view.configure(state='disabled')
        log.info('Экран журнала очищен. Полные файлы логов сохранены.')

    def _open_run_log(self):
        if self.run_log_path:self._open_path(self.run_log_path)

    def _handle_worker_event(self,event):
        kind=event['event']
        if kind=='log_file':
            path=Path(event['path']).resolve()
            if path.is_relative_to((BASE_DIR/'logs').resolve()) and path.suffix=='.log':
                self.run_log_path=path
                for button in self.run_log_buttons:button.configure(state='normal')
        elif kind=='browser_ready':
            self.browser_pid=event['pid']
            if self.browser_host:
                self.embed_button.configure(state='normal')
                self.browser_status.set('Chrome запущен. Окно можно встроить или оставить отдельным.')
                if self.embed_browser.get():self._embed_now()
            else:log.info('Chrome запущен в отдельном окне (встраивание — только Windows).')
        elif kind=='browser_closed':
            self._detach_browser();self.browser_pid=None
            self.embed_button.configure(state='disabled');self.browser_status.set('Браузер закрыт. Журнал и результаты доступны.')

    def _cancel_embed(self):
        if self._embed_job is not None:
            self.after_cancel(self._embed_job);self._embed_job=None

    def _embed_now(self):
        if not self.browser_host or not self.browser_pid:return
        self._cancel_embed();self.embed_browser.set(True);self._embed_started=time.monotonic()
        self.tabs.select(self.workspace_tab);self.update_idletasks();self._try_embed()

    def _try_embed(self):
        self._embed_job=None
        if not self.process or not self.browser_pid or not self.embed_browser.get():return
        try:
            if self.browser_host.attach(self.browser_pid,self.browser_surface.winfo_id()):
                self.browser_placeholder.place_forget();self.detach_button.configure(state='normal')
                self.browser_status.set('Chrome встроен. Разделитель над журналом можно перетаскивать.')
                log.info('Окно созданного Chrome встроено в GUI.');return
        except Exception:
            log.exception('Не удалось встроить Chrome; используется отдельное окно')
            self.browser_status.set('Встроить Chrome не удалось. Продолжайте в отдельном окне; подробности в журнале.');return
        timeout=self.active_config['timings']['browser_embed_timeout']
        if time.monotonic()-self._embed_started>=timeout:
            self.browser_status.set('Окно Chrome не найдено для встраивания. Можно повторить кнопкой «Встроить сейчас».')
            log.warning('За %.0f с окно созданного Chrome не найдено; генерация продолжается в отдельном окне.',timeout);return
        self._embed_job=self.after(int(self.active_config['timings']['browser_embed_poll']*1000),self._try_embed)

    def _resize_browser(self):
        if self.browser_host and self.browser_host.attached:
            try:self.browser_host.resize()
            except OSError:log.exception('Не удалось изменить размер встроенного Chrome')

    def _detach_browser(self):
        self._cancel_embed()
        if self.browser_host:
            try:self.browser_host.detach()
            except Exception:log.exception('Не удалось восстановить отдельное окно Chrome');return False
        self.browser_placeholder.place(relx=.5,rely=.5,anchor='center')
        self.detach_button.configure(state='disabled');return True

    def _separate_browser(self):
        if self._detach_browser():
            self.embed_browser.set(False);self.browser_status.set('Chrome работает в отдельном окне.')
            log.info('Chrome возвращён в отдельное окно.')

    def _toggle_embed(self):
        if self.embed_browser.get():self._embed_now()
        else:self._separate_browser()

    def _set_values(self,config):
        for name,var in self.variables.items():var.set(config['generation'][name])
        for name,var in self.path_variables.items():var.set(config['paths'][name])
        for name,var in self.timing_variables.items():var.set(str(config['timings'][name]))
        self.sections.delete('1.0','end');self.sections.insert('1.0','\n'.join(config['sections']))
        self.sync_before.set(config['moysklad']['sync_before_run']);self.include_archived.set(config['moysklad']['include_archived']);self.page_size.set(str(config['moysklad']['page_size']))

    def _gather(self):
        config=copy.deepcopy(DEFAULTS)
        for name,var in self.variables.items():
            config['generation'][name]=bool(var.get()) if isinstance(var,tk.BooleanVar) else int(var.get())
        config['paths']={name:var.get().strip() for name,var in self.path_variables.items()}
        config['sections']=[line.strip() for line in self.sections.get('1.0','end').splitlines() if line.strip()]
        for name,var in self.timing_variables.items():
            number=float(var.get().strip().replace(',','.'))
            config['timings'][name]=int(number) if TIMING_FIELDS[name][4] and number.is_integer() else number
        config['moysklad']={'sync_before_run':self.sync_before.get(),'include_archived':self.include_archived.get(),'page_size':int(self.page_size.get())}
        config['interface']={'embed_browser':self.embed_browser.get(),'auto_scroll_log':self.auto_scroll_log.get()}
        return validate_config(config)

    def _save(self):
        try:self.config=self._gather();save_config(self.config,self.config_path)
        except (ValueError,OSError) as exc:
            log.warning('Настройки не сохранены: %s',exc);messagebox.showerror('Настройки не сохранены',str(exc),parent=self);return False
        self.status.set(f'Настройки сохранены: {self.config_path.name}');return True

    def _reset_timings(self):
        for name,var in self.timing_variables.items():var.set(str(TIMING_FIELDS[name][1]))

    def _browse(self,key,directory):
        result=filedialog.askdirectory(parent=self) if directory else filedialog.askopenfilename(parent=self)
        if result:self.path_variables[key].set(result)

    def _choose_sections(self):
        try:
            path=Path(self.path_variables['catalog'].get().strip()).expanduser()
            frame=read_catalog(path if path.is_absolute() else BASE_DIR/path)
        except Exception as exc:messagebox.showerror('Каталог недоступен',str(exc),parent=self);return
        dialog=tk.Toplevel(self);dialog.title('Разделы каталога');dialog.geometry('850x550');dialog.transient(self)
        tree=ttk.Treeview(dialog,selectmode='extended');tree.pack(fill='both',expand=True,padx=12,pady=12)
        nodes={};paths={}
        for group in sorted(set(frame['group'])):
            parent='';parts=[]
            for part in group.split('/'):
                if not part:continue
                parts.append(part);path='/'.join(parts)
                if path not in nodes:nodes[path]=tree.insert(parent,'end',text=part,open=len(parts)<3);paths[nodes[path]]=path
                parent=nodes[path]
        current=set(self.sections.get('1.0','end').splitlines())
        tree.selection_set([nodes[path] for path in current if path in nodes])
        def apply():
            values=[paths[item] for item in tree.selection()]
            if values:self.sections.delete('1.0','end');self.sections.insert('1.0','\n'.join(values));dialog.destroy()
        ttk.Button(dialog,text='Использовать выбранные разделы',command=apply).pack(pady=(0,12))

    def _start(self,action):
        if self.process is not None:return
        if not self._save():return
        config=copy.deepcopy(self.config)
        needs_token=action=='sync' or (action=='run' and config['moysklad']['sync_before_run'])
        token=self.token.get().strip()
        if needs_token:
            try:token=resolve_token(BASE_DIR,token)
            except CatalogSyncError as exc:
                log.warning('Запуск отменён: %s',exc);self.tabs.select(self.api_tab);messagebox.showerror('МойСклад',str(exc),parent=self);return
        self.active_config=config;self.action=action
        self.session=uuid.uuid4().hex;self.run_log_path=None;self.browser_pid=None
        for button in self.run_log_buttons:button.configure(state='disabled')
        self.stop_path.unlink(missing_ok=True)
        command=[sys.executable,'-u',str(BASE_DIR/'stage5_batch.py'),'--config',str(self.config_path.resolve()),'--stop-file',str(self.stop_path)]
        if action=='check':command+=['--dry-run','--no-sync']
        elif action=='sync':command+=['--sync-only']
        elif action=='check_browser':command+=['--check-browser']
        elif action=='check_fresh_browser':command+=['--check-browser','--fresh-profile']
        env=os.environ.copy();env.update(PYTHONUTF8='1',PYTHONIOENCODING='utf-8',ECZ_GUI_SESSION=self.session)
        if token:env['MOYSKLAD_TOKEN']=token
        try:
            self.process=subprocess.Popen(command,cwd=BASE_DIR,env=env,stdin=subprocess.PIPE,stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                text=True,encoding='utf-8',errors='replace',bufsize=1,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name=='nt' else 0)
        except OSError as exc:
            log.exception('Не удалось создать рабочий процесс');messagebox.showerror('Не удалось запустить',str(exc),parent=self);return
        for button in (self.start_button,self.check_button,self.sync_button,self.browser_check_button,self.fresh_browser_button):button.configure(state='disabled')
        for button in (self.stop_button,self.continue_button,self.force_button):button.configure(state='normal')
        self.progress.configure(mode='indeterminate');self.progress.start(12)
        self.status.set({'check':'Проверяю каталог, фото и output…','sync':'Обновляю каталог МоегоСклада…','run':'Выполняется пакетная генерация…','check_browser':'Проверяю запуск Chrome и подключение драйвера…','check_fresh_browser':'Проверяю Chrome с новым временным профилем…'}[action])
        self.tabs.select(self.workspace_tab)
        log.info('Начата операция: %s',{'check':'проверка очереди','sync':'обновление каталога','run':'пакетная генерация','check_browser':'проверка браузера без генерации','check_fresh_browser':'проверка с чистым временным профилем без генерации'}[action])
        process=self.process
        session=self.session
        def reader():
            try:
                for line in process.stdout:
                    event=parse_event(line,session)
                    if event:self.events.put(('event',event))
                    else:logging.getLogger('ecz.worker').info(line.rstrip('\r\n'))
            except Exception:log.exception('Ошибка чтения вывода рабочего процесса')
            finally:
                self.events.put(('exit',process.wait()))
                process.stdout.close()
        threading.Thread(target=reader,daemon=True).start()

    def _drain(self):
        for _ in range(200):
            try:kind,value=self.events.get_nowait()
            except queue.Empty:break
            if kind=='line':
                self._append_log(value)
                match=re.search(r'\[(\d+)/(\d+)\]',value)
                if match:
                    self.progress.stop();self.progress.configure(mode='determinate',maximum=int(match[2]),value=int(match[1])-1)
                    self.status.set(value.strip())
                if 'Ручное действие' in value or 'Войдите в ChatGPT' in value:self.status.set('Нужно действие в браузере. Затем нажмите «Продолжить после входа».')
                if 'Отчёт:' in value:self._reload_report()
            elif kind=='event':self._handle_worker_event(value)
            else:
                self._finished(value)
                if self.closing:return
        self.after(150,self._drain)

    def _finished(self,code):
        process=self.process
        self._detach_browser();self.browser_pid=None;self.embed_button.configure(state='disabled')
        if process and process.stdin:process.stdin.close()
        self.process=None;self.stop_path.unlink(missing_ok=True);self.progress.stop()
        self.browser_status.set('Обработка завершена. Журнал и результаты доступны.')
        for button in (self.start_button,self.check_button,self.sync_button,self.browser_check_button,self.fresh_browser_button):button.configure(state='normal')
        for button in (self.stop_button,self.continue_button,self.force_button):button.configure(state='disabled')
        self._reload_report()
        self.status.set('Готово' if code==0 else ('Остановлено пользователем' if code==130 else f'Завершилось с ошибкой (код {code}). Откройте журнал.'))
        log.log(logging.INFO if code in (0,130) else logging.ERROR,'Рабочий процесс завершён; код %s.',code)
        if code==0 and self.action=='run':self.progress.configure(value=self.progress['maximum'])
        if self.closing:self.destroy();return
        if code==0 and self.action=='sync':self.after(100,lambda:self._start('check'))

    def _reload_report(self):
        path=resolve_path(self.active_config,'output')/'_batch_report.csv'
        if path.exists():
            try:
                with path.open(encoding='utf-8-sig',newline='') as stream:self.rows=list(csv.DictReader(stream))
            except OSError:return
        self._show_rows()

    def _show_rows(self):
        if not hasattr(self,'tree'):return
        self.tree.delete(*self.tree.get_children())
        query=self.search.get().casefold();selected=self.filter.get()
        for index,row in enumerate(self.rows):
            status=row.get('status','');done=status in {'ok','already_generated'}
            if query and query not in (row.get('name','')+' '+row.get('group','')).casefold():continue
            if selected=='Готовые' and not done:continue
            if selected=='К генерации' and status!='ready':continue
            if selected=='Нет фото' and status!='no_photo':continue
            if selected=='Ошибки' and status in {'ok','already_generated','ready'}:continue
            self.tree.insert('','end',iid=str(index),values=(row.get('name',''),STATUS.get(status,status),row.get('saved',0),row.get('group',''),row.get('folder','')))
        done=sum(r.get('status') in {'ok','already_generated'} for r in self.rows)
        ready=sum(r.get('status')=='ready' for r in self.rows)
        missing=sum(r.get('status')=='no_photo' for r in self.rows)
        self.summary.set(f'В выбранных разделах: {len(self.rows)}   ·   Готово: {done}   ·   К генерации: {ready}   ·   Нет фото: {missing}')

    def _open_path(self,path):
        path=Path(path)
        if not path.exists():return
        if os.name=='nt':os.startfile(path)
        else:subprocess.Popen(['xdg-open',str(path)],stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

    def _open_output(self):
        path=resolve_path(self.config,'output');path.mkdir(parents=True,exist_ok=True);self._open_path(path)

    def _open_selected(self):
        selection=self.tree.selection()
        if selection:
            row=self.rows[int(selection[0])]
            if row.get('folder'):self._open_path(resolve_path(self.active_config,'output')/row['folder'])

    def _continue(self):
        if self.process and self.process.stdin:
            try:self.process.stdin.write('y\n');self.process.stdin.flush()
            except (OSError,ValueError):pass

    def _stop(self):
        if self.process:
            self.stop_path.write_text('stop',encoding='utf-8')
            if self.process.stdin:
                try:self.process.stdin.write('n\n');self.process.stdin.flush()
                except (OSError,ValueError):pass
            self.status.set('Остановка: дождитесь завершения текущей операции…')

    def _force(self):
        if self.process:
            self._detach_browser()
            self._stop();self.process.terminate();self.status.set('Процесс принудительно завершён')
            log.warning('Пользователь принудительно завершил рабочий процесс.')

    def _close(self):
        if self.process:self.closing=True;self._stop();return
        try:save_config(self._gather(),self.config_path)
        except (ValueError,OSError):pass
        self.destroy()

    def _callback_exception(self,kind,value,tb):
        log.error('Ошибка обработчика интерфейса',exc_info=(kind,value,tb))
        self.status.set('Ошибка интерфейса. Подробности — в журнале и логе GUI.')

    def destroy(self):
        if hasattr(self,'browser_placeholder'):self._detach_browser()
        super().destroy()


def main():
    parser=argparse.ArgumentParser();parser.add_argument('--config',type=Path,default=DEFAULT_CONFIG_PATH)
    args=parser.parse_args()
    events=queue.Queue()
    log_path=setup_gui_logging(events,BASE_DIR/'logs')
    install_exception_hooks();prepare_dpi_awareness()
    try:app=EczApp(args.config,events,log_path)
    except Exception as exc:
        log.exception('Не удалось открыть окно приложения')
        root=tk.Tk();root.withdraw();messagebox.showerror('Не удалось открыть окно',f'{exc}\n\nПодробности: {log_path}');root.destroy();close_gui_logging();return 1
    try:app.mainloop();return 0
    finally:close_gui_logging()

if __name__=='__main__':raise SystemExit(main())
