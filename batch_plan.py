"""Построение очереди без браузера; используется CLI и графическим окном."""
from collections import Counter
from catalog_match import load_products,index_photos,find_photo,norm
from completion_registry import product_key
from storage import safe_name


def make_plan(products,photos,registry,skip_completed=True):
    state=registry.scan(products)
    names=Counter(norm(safe_name(row['name'])) for row in products.to_dict('records'))
    rows=[];queue=[]
    for item in products.to_dict('records'):
        existing=state[product_key(item)]
        row={'id':item.get('id',''),'name':item['name'],'group':item['group'],
             'status':'','photo':'','chat_url':existing.get('chat_url',''),
             'saved':existing.get('saved',0),'error':'','folder':existing.get('folder','')}
        if skip_completed and existing['completed']:
            row['status']='already_generated'
        elif names[norm(safe_name(item['name']))]>1 or existing['ambiguous']:
            row['status']='ambiguous_name';row['error']='Имена товаров/папок после нормализации неоднозначны'
        else:
            try:photo=find_photo(item['name'],photos)
            except ValueError as exc:
                row['status']='ambiguous_photo';row['error']=str(exc);photo=None
            if not row['status']:
                if photo is None:row['status']='no_photo'
                else:
                    row['status']='ready';row['photo']=str(photo)
                    queue.append({**item,'photo':photo})
        rows.append(row)
    return rows,queue
