"""Встраивание собственного окна Chrome в Tk на Windows; без дополнительных пакетов.

Другие окна Chrome не выбираются: PID приходит от созданного UC-драйвера.
Сохраняем и восстанавливаем родителя, оформление и положение окна.
"""
import ctypes
import os
from dataclasses import dataclass

WS_CHILD=0x40000000
WS_POPUP=0x80000000
WS_VISIBLE=0x10000000
WS_MINIMIZE=0x20000000
WS_MAXIMIZE=0x01000000
WS_DECORATIONS=0x00C00000|0x00040000|0x00020000|0x00010000|0x00080000
WS_EX_APPWINDOW=0x00040000


def prepare_dpi_awareness():
    if os.name!='nt':return
    try:
        user32=ctypes.WinDLL('user32',use_last_error=True)
        fn=user32.SetProcessDpiAwarenessContext
        fn.argtypes=[ctypes.c_void_p];fn.restype=ctypes.c_int
        fn(ctypes.c_void_p(-4)) # per-monitor v2, до первого окна Tk
    except (AttributeError,OSError):
        try:ctypes.windll.user32.SetProcessDPIAware()
        except (AttributeError,OSError):pass


class Win32Backend:
    def __init__(self):
        if os.name!='nt':raise OSError('Встраивание Chrome доступно только в Windows')
        from ctypes import wintypes as w
        self.w=w;self.api=ctypes.WinDLL('user32',use_last_error=True)
        self._bind('IsWindow',[w.HWND],w.BOOL)
        self._bind('IsWindowVisible',[w.HWND],w.BOOL)
        self._bind('IsZoomed',[w.HWND],w.BOOL)
        self._bind('GetParent',[w.HWND],w.HWND)
        self._bind('GetWindow',[w.HWND,w.UINT],w.HWND)
        self._bind('GetWindowThreadProcessId',[w.HWND,ctypes.POINTER(w.DWORD)],w.DWORD)
        self._bind('GetClassNameW',[w.HWND,w.LPWSTR,ctypes.c_int],ctypes.c_int)
        self._bind('GetWindowRect',[w.HWND,ctypes.POINTER(w.RECT)],w.BOOL)
        self._bind('GetClientRect',[w.HWND,ctypes.POINTER(w.RECT)],w.BOOL)
        self._bind('SetParent',[w.HWND,w.HWND],w.HWND)
        self._bind('ShowWindow',[w.HWND,ctypes.c_int],w.BOOL)
        self._bind('SetWindowPos',[w.HWND,w.HWND,ctypes.c_int,ctypes.c_int,ctypes.c_int,ctypes.c_int,w.UINT],w.BOOL)
        self.enum_proc=ctypes.WINFUNCTYPE(w.BOOL,w.HWND,w.LPARAM)
        self._bind('EnumWindows',[self.enum_proc,w.LPARAM],w.BOOL)
        get_name='GetWindowLongPtrW' if ctypes.sizeof(ctypes.c_void_p)==8 else 'GetWindowLongW'
        set_name='SetWindowLongPtrW' if ctypes.sizeof(ctypes.c_void_p)==8 else 'SetWindowLongW'
        self.get_long=self._bind(get_name,[w.HWND,ctypes.c_int],ctypes.c_ssize_t)
        self.set_long=self._bind(set_name,[w.HWND,ctypes.c_int,ctypes.c_ssize_t],ctypes.c_ssize_t)

    def _bind(self,name,args,result):
        fn=getattr(self.api,name);fn.argtypes=args;fn.restype=result;return fn

    def valid(self,hwnd):return bool(self.api.IsWindow(hwnd))
    def pid(self,hwnd):
        pid=self.w.DWORD();self.api.GetWindowThreadProcessId(hwnd,ctypes.byref(pid));return pid.value
    def parent(self,hwnd):return self.api.GetParent(hwnd) or 0
    def style(self,hwnd,extended=False):return self.get_long(hwnd,-20 if extended else -16)&0xFFFFFFFF
    def set_style(self,hwnd,value,extended=False):
        ctypes.set_last_error(0)
        previous=self.set_long(hwnd,-20 if extended else -16,value)
        if not previous and ctypes.get_last_error():raise ctypes.WinError(ctypes.get_last_error())
    def set_parent(self,hwnd,parent):
        ctypes.set_last_error(0);previous=self.api.SetParent(hwnd,parent)
        if not previous and ctypes.get_last_error():raise ctypes.WinError(ctypes.get_last_error())
    def rect(self,hwnd,client=False):
        value=self.w.RECT()
        fn=self.api.GetClientRect if client else self.api.GetWindowRect
        if not fn(hwnd,ctypes.byref(value)):raise ctypes.WinError(ctypes.get_last_error())
        return value.left,value.top,value.right-value.left,value.bottom-value.top
    def position(self,hwnd,x,y,width,height):
        if not self.api.SetWindowPos(hwnd,0,x,y,max(1,width),max(1,height),0x0004|0x0010|0x0020):
            raise ctypes.WinError(ctypes.get_last_error())
    def show(self,hwnd,maximized=False):self.api.ShowWindow(hwnd,3 if maximized else 9)
    def maximized(self,hwnd):return bool(self.api.IsZoomed(hwnd))

    def find(self,pid):
        candidates=[]
        @self.enum_proc
        def callback(hwnd,lparam):
            if self.pid(hwnd)==pid and self.api.IsWindowVisible(hwnd) and not self.api.GetWindow(hwnd,4):
                name=ctypes.create_unicode_buffer(256);self.api.GetClassNameW(hwnd,name,256)
                if name.value.startswith('Chrome_WidgetWin_'):
                    try:
                        _,_,width,height=self.rect(hwnd)
                        if width>=300 and height>=200:candidates.append((width*height,hwnd))
                    except OSError:pass
            return True
        self.api.EnumWindows(callback,0)
        return max(candidates,key=lambda item:item[0])[1] if candidates else None


@dataclass
class WindowState:
    hwnd:int
    pid:int
    parent:int
    style:int
    extended:int
    rect:tuple
    maximized:bool


class BrowserHost:
    def __init__(self,backend=None):self.backend=backend or Win32Backend();self.state=None;self.container=None
    @property
    def attached(self):
        return bool(self.state and self.backend.valid(self.state.hwnd) and self.backend.pid(self.state.hwnd)==self.state.pid)

    def attach(self,pid,container):
        if type(pid) is not int or pid<=0:raise ValueError('Не получен PID созданного браузера')
        if self.attached:
            if self.state.pid==pid and self.container==container:self.resize();return True
            self.detach()
        self.state=None;self.container=None
        hwnd=self.backend.find(pid)
        if not hwnd:return False
        if self.backend.pid(hwnd)!=pid:raise RuntimeError('Окно не принадлежит созданному браузеру')
        if not self.backend.valid(container):raise RuntimeError('Контейнер браузера ещё не готов')
        state=WindowState(hwnd,pid,self.backend.parent(hwnd),self.backend.style(hwnd),self.backend.style(hwnd,True),
                          self.backend.rect(hwnd),self.backend.maximized(hwnd))
        self.state=state;self.container=container
        try:
            self.backend.show(hwnd)
            self.backend.set_style(hwnd,(state.style&~(WS_POPUP|WS_DECORATIONS|WS_MINIMIZE|WS_MAXIMIZE))|WS_CHILD|WS_VISIBLE)
            self.backend.set_style(hwnd,state.extended&~WS_EX_APPWINDOW,True)
            self.backend.set_parent(hwnd,container)
            self.resize()
        except Exception:
            self.detach()
            raise
        return True

    def resize(self):
        if not self.attached:return
        if not self.backend.valid(self.container):raise RuntimeError('Контейнер браузера закрыт')
        _,_,width,height=self.backend.rect(self.container,True)
        if width>0 and height>0:self.backend.position(self.state.hwnd,0,0,width,height)

    def detach(self):
        if not self.attached:self.state=None;self.container=None;return
        state=self.state
        parent=state.parent if self.backend.valid(state.parent) else 0
        if self.backend.parent(state.hwnd)!=parent:self.backend.set_parent(state.hwnd,parent)
        self.backend.set_style(state.hwnd,state.style)
        self.backend.set_style(state.hwnd,state.extended,True)
        self.backend.position(state.hwnd,*state.rect)
        self.backend.show(state.hwnd,state.maximized)
        self.state=None;self.container=None
