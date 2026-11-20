"""Небольшой канал событий worker → GUI поверх уже открытого stdout."""
import json
import os
import sys

PREFIX='@@ECZ_GUI_EVENT@@'


def emit_event(kind,**payload):
    session=os.environ.get('ECZ_GUI_SESSION','')
    if not session:return
    packet={'session':session,'event':kind,**payload}
    try:
        sys.stdout.write(PREFIX+json.dumps(packet,ensure_ascii=False)+'\n')
        sys.stdout.flush()
    except (OSError,ValueError):pass


def parse_event(line,session):
    if not session or not line.startswith(PREFIX):return None
    try:value=json.loads(line[len(PREFIX):])
    except (ValueError,TypeError):return None
    if not isinstance(value,dict) or value.get('session')!=session:return None
    if value.get('event')=='browser_ready' and type(value.get('pid')) is int and value['pid']>0:return value
    if value.get('event')=='browser_closed':return value
    if value.get('event')=='log_file' and isinstance(value.get('path'),str):return value
    return None
