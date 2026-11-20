"""Офлайн-проверки канала GUI, постоянного журнала и переноса окна Chrome."""
import contextlib
import io
import json
import logging
import os
import queue
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from browser_embed import BrowserHost,WS_CHILD,WS_POPUP,WS_DECORATIONS,WS_EX_APPWINDOW,WS_MAXIMIZE
from gui_events import emit_event,parse_event,PREFIX
from gui_logging import setup_gui_logging,close_gui_logging,install_exception_hooks


class GuiEventsTests(unittest.TestCase):
    def test_without_gui_session_cli_output_is_unchanged(self):
        with patch.dict(os.environ,{'ECZ_GUI_SESSION':''}),contextlib.redirect_stdout(io.StringIO()) as out:
            emit_event('browser_ready',pid=42)
        self.assertEqual(out.getvalue(),'')

    def test_only_current_session_events_are_accepted(self):
        with patch.dict(os.environ,{'ECZ_GUI_SESSION':'session'}),contextlib.redirect_stdout(io.StringIO()) as out:
            emit_event('browser_ready',pid=42)
        packet=parse_event(out.getvalue(),'session')
        self.assertEqual(packet['pid'],42)
        self.assertIsNone(parse_event(out.getvalue(),'another-session'))
        for bad in [PREFIX+'{broken',PREFIX+'[]',PREFIX+json.dumps({'session':'session','event':'browser_ready','pid':True}),
                    PREFIX+json.dumps({'session':'session','event':'browser_ready','pid':-1})]:
            self.assertIsNone(parse_event(bad,'session'))


class GuiLoggingTests(unittest.TestCase):
    def tearDown(self):close_gui_logging()

    def test_live_lines_and_full_file_include_worker_and_gui_traceback(self):
        events=queue.Queue()
        with tempfile.TemporaryDirectory() as tmp:
            path=setup_gui_logging(events,Path(tmp)/'logs')
            logging.getLogger('ecz.gui').info('Окно открыто')
            raw='12:00:00 | INFO    | stage5_batch           | Товар сохранён'
            logging.getLogger('ecz.worker').info(raw)
            try:raise ValueError('test failure')
            except ValueError:logging.getLogger('ecz.gui').exception('Ошибка окна')
            close_gui_logging()
            text=path.read_text(encoding='utf-8')
            self.assertIn('Окно открыто',text);self.assertIn(raw,text)
            self.assertIn('Traceback',text);self.assertIn('ValueError: test failure',text)
            lines=[]
            while not events.empty():lines.append(events.get_nowait())
            self.assertEqual(len(lines),3)
            self.assertEqual(lines[1],('line',raw+'\n'))
            self.assertNotIn('ecz.worker',text)

    def test_exception_hooks_record_background_failures(self):
        old_sys=sys.excepthook;old_thread=threading.excepthook
        try:
            with tempfile.TemporaryDirectory() as tmp:
                path=setup_gui_logging(queue.Queue(),tmp);install_exception_hooks()
                try:raise RuntimeError('uncaught')
                except RuntimeError:
                    kind,error,tb=sys.exc_info();sys.excepthook(kind,error,tb)
                close_gui_logging()
                self.assertIn('RuntimeError: uncaught',path.read_text(encoding='utf-8'))
        finally:sys.excepthook=old_sys;threading.excepthook=old_thread


class FakeWindows:
    def __init__(self):
        self.window=101;self.owner_pid=77;self.host=202;self.alive=True
        self.parent_value=0;self.styles={False:WS_POPUP|WS_DECORATIONS,True:WS_EX_APPWINDOW}
        self.original_styles=self.styles.copy();self.positions=[];self.parents=[];self.fail_parent_once=False
    def valid(self,hwnd):return hwnd==self.host or (self.alive and hwnd==self.window)
    def pid(self,hwnd):return self.owner_pid
    def find(self,pid):return self.window if pid==77 and self.alive else None
    def parent(self,hwnd):return self.parent_value
    def style(self,hwnd,extended=False):return self.styles[extended]
    def set_style(self,hwnd,value,extended=False):self.styles[extended]=value
    def rect(self,hwnd,client=False):return (0,0,1100,650) if client else (20,30,1280,850)
    def maximized(self,hwnd):return False
    def position(self,hwnd,*rect):self.positions.append((hwnd,*rect))
    def show(self,*args):pass
    def set_parent(self,hwnd,parent):
        if self.fail_parent_once:self.fail_parent_once=False;raise OSError('blocked by Windows')
        self.parent_value=parent;self.parents.append((hwnd,parent))


class BrowserEmbeddingTests(unittest.TestCase):
    def setUp(self):self.api=FakeWindows();self.host=BrowserHost(self.api)

    def test_attach_resize_and_restore_original_window(self):
        self.assertTrue(self.host.attach(77,202));self.assertTrue(self.host.attached)
        self.assertEqual(self.api.parent_value,202)
        self.assertTrue(self.api.styles[False]&WS_CHILD)
        self.assertFalse(self.api.styles[False]&WS_POPUP)
        self.assertEqual(self.api.positions[-1],(101,0,0,1100,650))
        self.host.resize();self.host.detach()
        self.assertEqual(self.api.parent_value,0)
        self.assertEqual(self.api.styles,self.api.original_styles)
        self.assertEqual(self.api.positions[-1],(101,20,30,1280,850))
        self.assertFalse(self.host.attached)

    def test_another_process_window_is_never_attached(self):
        self.assertFalse(self.host.attach(88,202));self.assertEqual(self.api.parents,[])
        self.api.owner_pid=88
        with self.assertRaisesRegex(RuntimeError,'не принадлежит'):self.host.attach(77,202)
        self.assertEqual(self.api.parents,[])

    def test_failed_attachment_rolls_back_window_decoration(self):
        self.api.fail_parent_once=True
        with self.assertRaises(OSError):self.host.attach(77,202)
        self.assertEqual(self.api.parent_value,0)
        self.assertEqual(self.api.styles,self.api.original_styles)
        self.assertFalse(self.host.attached)

    def test_persistent_parent_error_still_restores_unattached_window_styles(self):
        def blocked(hwnd,parent):raise OSError('DPI mismatch')
        self.api.set_parent=blocked
        with self.assertRaises(OSError):self.host.attach(77,202)
        self.assertEqual(self.api.styles,self.api.original_styles)
        self.assertFalse(self.host.attached)

    def test_closed_or_reused_handle_is_not_modified_on_detach(self):
        self.host.attach(77,202);count=len(self.api.parents)
        self.api.owner_pid=88
        self.host.detach();self.assertEqual(len(self.api.parents),count)
        self.assertIsNone(self.host.state)

    def test_delayed_window_can_be_found_on_next_attempt(self):
        self.api.alive=False
        self.assertFalse(self.host.attach(77,202))
        self.api.alive=True
        self.assertTrue(self.host.attach(77,202))

    def test_maximized_browser_becomes_regular_child_and_restores_its_style(self):
        self.api.styles[False]|=WS_MAXIMIZE;original=self.api.styles.copy()
        self.host.attach(77,202)
        self.assertFalse(self.api.styles[False]&WS_MAXIMIZE)
        self.host.detach();self.assertEqual(self.api.styles,original)


if __name__=='__main__':unittest.main()
