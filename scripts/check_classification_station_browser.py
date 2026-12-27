"""Optional Chromium UI smoke test with artificial catalog/API.
Usage: python scripts/check_classification_station_browser.py
Optional ECZ_CHROMIUM_PATH points to an existing Chromium executable.
Install Playwright + Chromium separately, never needed in production.
Screenshots are written only if ECZ_STATION_SCREENSHOTS is set.
"""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright
from urllib.parse import urlparse
import json
web=Path(__file__).resolve().parents[1]/'app/web'
screenshot_dir=os.environ.get('ECZ_STATION_SCREENSHOTS')
if screenshot_dir: Path(screenshot_dir).mkdir(parents=True,exist_ok=True)
def screenshot(page, name):
    if screenshot_dir: page.screenshot(path=str(Path(screenshot_dir)/name),full_page=True)
html=(web/'admin.html').read_text().replace('<!-- CLASSIFICATION_SECTION -->',(web/'classification.html').read_text()).replace('<!-- CLASSIFICATION_ASSETS -->','<link rel="stylesheet" href="/classification.css"><script src="/classification.js" defer></script>')
codes=['bakery','cafe','coffee_shop','confectioners','confectionery_production','fastfood','grocery','production','restaurant','pizzeria','supermarket','sushi_asian']
names=['Пекарня','Кафе','Кофейня','Кондитеры-любители','Кондитерское производство','Фастфуд','Продуктовый магазин','Пищевое производство','Ресторан','Пиццерия','Супермаркет','Суши и азиатская кухня']
goods=['Моцарелла пр-т кубик 1 кг','Сыр сливочный творожный 65%','Мука пшеничная высший сорт 25 кг','Тесто дрожжевое слоёное 500 г','Малина дробь замороженная','Картофель фри 9/9 2,5 кг','Котлета говяжья 60/70','Рис круглозёрный','Сливки 33% 1 л','Масло сливочное 82,5%','Фарш куриный 1 кг','Соус томатный для пиццы']
items=[dict(item_id=str(i+1),name=name,status='new',version=0,business_codes=[],note=None,group_path='Продукты / Оптовый каталог',article=f'Т-{i+1:04}') for i,name in enumerate(goods)]
writes=[]
def mock(route):
    req=route.request;path=urlparse(req.url).path
    if path=='/classification':return route.fulfill(status=200,content_type='text/html',body=html)
    if path=='/api/me':data={'role':'administrator','actor':'TEST','can_reset':True}
    elif path=='/api/businesses':data=[dict(code=c,name=n,assignable=True) for c,n in zip(codes,names)]
    elif path=='/api/classification/summary':data={'total':2152,'counts':{'new':2115,'classified':11,'none':26,'deferred':0}}
    elif path=='/api/queue':data=items
    elif path.endswith('/photo'):return route.fulfill(status=404,body='')
    elif path.endswith('/history'):data=[]
    elif path.startswith('/api/items/'):
        data=next(i for i in items if i['item_id']==path.split('/')[-1])
        if req.method=='POST':
            body=req.post_data_json;writes.append(body);data={**data,'version':data['version']+1,'status':body['status'],'business_codes':body['business_codes']}
    elif path=='/api/classification/batch':
        body=req.post_data_json;writes.append(body);data={'changed':len(body['items']),'unchanged':0}
    elif (web/path[1:]).is_file():
        f=web/path[1:];return route.fulfill(status=200,content_type='text/css' if f.suffix=='.css' else 'text/javascript',body=f.read_bytes())
    else:return route.fulfill(status=404,body='')
    route.fulfill(status=200,content_type='application/json',body=json.dumps(data,ensure_ascii=False))
def check_queue_layout(page, *, full_row=False, batch=False):
    geometry=page.locator('#queue').evaluate('''queue => {
        const panel=queue.closest('.up-next'),workbench=panel.closest('.classification-workbench');
        const q=queue.getBoundingClientRect(),p=panel.getBoundingClientRect(),w=workbench.getBoundingClientRect();
        const boxes=[...queue.querySelectorAll('.card')].map(card=>card.getBoundingClientRect());
        const tops=[...new Set(boxes.map(box=>Math.round(box.top)))];
        return {count:boxes.length,rows:tops.length,panelWidth:p.width,workbenchWidth:w.width,
                overflow:queue.scrollWidth>queue.clientWidth+1,
                inside:boxes.every(box=>box.left>=q.left-1&&box.right<=q.right+1)};
    }''')
    assert geometry['count']==12,geometry
    assert not geometry['overflow'] and geometry['inside'],geometry
    if batch:
        assert geometry['panelWidth']<geometry['workbenchWidth']*.75,geometry
    else:
        assert abs(geometry['panelWidth']-geometry['workbenchWidth'])<=2,geometry
        assert geometry['rows']==1 if full_row else geometry['rows']>1,geometry

with sync_playwright() as pw:
    browser=pw.chromium.launch(executable_path=os.environ.get('ECZ_CHROMIUM_PATH') or None,args=['--no-sandbox','--disable-dev-shm-usage'])
    page=browser.new_page(viewport={'width':1800,'height':920},color_scheme='dark')
    errors=[]
    page.on('pageerror',lambda e: errors.append(str(e)))
    page.on('dialog',lambda d:d.accept())
    page.route('**/*',lambda route: mock(route) if urlparse(route.request.url).netloc=='station.test' else route.abort())
    page.goto('http://station.test/classification')
    page.locator('#baskets .basket').last.wait_for()
    page.wait_for_timeout(800)
    check_queue_layout(page,full_row=True)
    screenshot(page, 'ecz_station_dark.png')
    page.locator('#search').focus()
    page.keyboard.press('1')
    assert page.locator('#single-count').inner_text()=='Выбрано: 0'
    page.locator('#search').fill('')
    page.wait_for_timeout(600)
    page.wait_for_function("document.querySelector('#classification-section').getAttribute('aria-busy')==='false'")
    page.locator('#class-focus').click()
    check_queue_layout(page,full_row=True)
    page.keyboard.press('1');page.keyboard.press('2')
    assert page.locator('#single-count').inner_text()=='Выбрано: 2'
    assert page.locator('#baskets .crate-load:visible').count()==2
    assert not writes
    # Native drag selects another crate, but still does not write.
    page.locator('#product').drag_to(page.locator('#baskets .basket').nth(2))
    assert page.locator('#single-count').inner_text()=='Выбрано: 3'
    page.keyboard.press('3')
    assert page.locator('#single-count').inner_text()=='Выбрано: 2'
    assert not writes
    screenshot(page, 'ecz_station_selected.png')
    page.keyboard.press('Control+Enter')
    page.wait_for_function("document.querySelector('#class-combo').textContent==='×1'")
    page.wait_for_function("document.querySelector('#product h2')?.textContent.includes('Сыр сливочный')")
    page.wait_for_function("document.querySelector('#classification-section').getAttribute('aria-busy')==='false'")
    page.keyboard.press('g')
    page.locator('#batch-panel').wait_for()
    check_queue_layout(page,batch=True)
    page.locator('#queue .card').nth(0).click()
    page.locator('#queue .card').nth(2).click(modifiers=['Shift'])
    page.keyboard.press('1')
    assert page.locator('#batch-count').inner_text()=='Выбрано: 3 из 100'
    assert page.locator('#batch-baskets .crate-load:visible').count()==1
    screenshot(page, 'ecz_station_batch.png')
    page.keyboard.press('Control+Enter')
    page.wait_for_function("document.querySelector('#class-combo').textContent==='×2'")
    assert page.locator('#class-session').inner_text()=='4'
    page.wait_for_function("document.querySelector('#classification-section').getAttribute('aria-busy')==='false'")
    page.keyboard.press('g')
    page.locator('#product h2').wait_for()
    page.keyboard.press('Escape')
    page.locator('#theme-toggle').click()
    page.wait_for_timeout(500)
    screenshot(page, 'ecz_station_light.png')
    for width in (1366,1024,768):
        page.set_viewport_size({'width':width,'height':844})
        check_queue_layout(page)
    page.set_viewport_size({'width':390,'height':844})
    page.wait_for_timeout(400)
    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1'), page.evaluate('document.documentElement.scrollWidth')
    check_queue_layout(page)
    screenshot(page, 'ecz_station_mobile.png')
    assert page.locator('.actions').evaluate("e => getComputedStyle(e).position")=='fixed'
    page.emulate_media(reduced_motion='reduce')
    page.wait_for_function("document.querySelector('#class-effects').disabled")
    assert page.locator('#class-effects').is_disabled()
    assert page.locator('html').get_attribute('data-reduce-motion')=='true'
    assert not errors,errors
    print('Browser: keyboard, actual GSAP/DOM, 12 crates, batch Ctrl+Enter, dark/light, full-width queue on desktop, wrapping on tablet/phone, no horizontal overflow, no JS errors.')
    browser.close()
