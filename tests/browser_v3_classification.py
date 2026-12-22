"""Offline Chromium acceptance. Run explicitly from the lab with tests on PYTHONPATH."""
import asyncio
import json
from pathlib import Path
import re
import sys
from time import perf_counter
from urllib.parse import urlsplit

from playwright.async_api import async_playwright
from test_v3_classification import Classification

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "static"
PROOF = ROOT.parent / "ui-proof"
PROOF.mkdir(exist_ok=True)


def html(fixture, locale):
    links = "".join(f'<link rel="stylesheet" href="/{css}">' for css in
                    re.findall(r'href="(css/[^"?]+)', (STATIC / "index.html").read_text(encoding="utf8")))
    return f"""<!doctype html><html lang="{locale}" data-theme="light"><meta charset="utf-8">{links}
<body><div style="height:100%;padding:22px 28px"><div class="settings-tab-content memory-canvas-content">
<div class="memory-canvas-body"><div class="memory-panel-content" id="mount"></div></div></div></div>
<script src="/libs/vue.global.prod.js"></script><script>const SettingsMixin={{}}, getBaseUrl=()=>'';</script>
<script src="/js/icons.js"></script><script src="/js/memory-entries.js"></script>
<script src="/js/memory-history.js"></script><script src="/js/memory-journal.js"></script><script src="/js/memory-v3.js"></script><script>
const app=Vue.createApp(SK_COMPONENTS['memory-v3-center'],{{locale:'{locale}',scope:{{
  key:{json.dumps(fixture.key)},version:{{engine:'v3',profile_id:'fixture'}},signal:new AbortController().signal}}}});
for(const [name,component] of Object.entries(SK_COMPONENTS))app.component(name,component);
app.component('app-icon',SK_ICONS.component);
app.config.errorHandler=e=>console.error(e.stack);
app.mount('#mount');</script></body></html>"""


async def exercise(browser, locale, width):
    prefix = f"{locale}-{width}"
    fixture = Classification()
    await fixture.asyncSetUp()
    from src.api import v3_history
    fixture.app.include_router(v3_history.router)
    model = fixture.configure()
    zh = locale == 'zh'
    def t(a,b):
        return a if zh else b
    fixture.seed(t("生活","Daily life"), t("晨跑三公里","Ran three kilometres before breakfast"))
    fixture.seed(t("日常","Routine"), t("周末去游泳","Went swimming on Saturday"))
    fixture.seed("Restricted", "Excluded entry", forgotten=True)
    sport = t("运动","Exercise")
    related = t("饮食","Nutrition")
    model.return_value = json.dumps({"groups": {sport:[1]}})
    scale = "scale" in sys.argv
    if scale:
        from src.memory.long_term_store import LongTermFact
        from src.memory.v3.store import load_facts, save_facts
        with fixture.m.facts.transaction() as db:
            save_facts(db,load_facts(db)+[LongTermFact("Record "+str(i),id="item"+str(i),
                is_manual=True,source="manual") for i in range(939)])
    errors, posts, shots, api = [], [], [], []
    page = await browser.new_page(viewport={"width":width,"height":900},service_workers="block")
    page.set_default_timeout(10000)
    page.on('console',lambda msg:errors.append(msg.text[:450]) if msg.type=="error" else None)
    page.on("pageerror", lambda e: errors.append(str(e)))

    async def route(handler):
        req = handler.request
        url = urlsplit(req.url)
        if url.netloc != "localhost":
            errors.append(url.netloc)
            return await handler.abort()
        path = url.path
        if path == '/':
            return await handler.fulfill(content_type="text/html; charset=utf-8",body=html(fixture,locale))
        if path.startswith(('/css/', '/libs/', '/js/')):
            file = (STATIC / path[1:]).resolve()
            assert file.is_relative_to(STATIC)
            return await handler.fulfill(path=file)
        if not path.startswith('/memory/fixture/v3/'):
            return await handler.abort()
        headers = {k:v for k,v in req.headers.items() if k in ('content-type','x-memory-version','origin')}
        assert headers.get('x-memory-version') == fixture.key
        start = perf_counter()
        if req.method == "POST":
            posts.append(path.split('/v3/')[1].split('/')[-1])
        res = await fixture.client.request(req.method, req.url,
                                           headers=headers, content=req.post_data)
        api.append([req.method,path.split('/')[-1],res.status_code,round(1000*(perf_counter()-start))])
        await handler.fulfill(status=res.status_code,headers=dict(res.headers),body=res.content)

    def state():
        with fixture.m.facts._connection(write=False) as db:
            return [sorted(map(tuple, db.execute('SELECT * FROM '+name))) for name in
                    ('v3_facts','topic_member','topic','topic_digest')]
    def action(name):
        return page.locator(f'[data-v3-action="{name}"]').first
    async def shot(name):
        await page.evaluate("document.fonts.ready")
        overflow = await page.evaluate("""() => [...document.querySelectorAll('.memory-panel-content,.mv3,.mv3-content,article,fieldset')].filter(el=>el.scrollWidth>el.clientWidth+2).map(el=>[el.className,el.clientWidth,el.scrollWidth])""")
        file = f"{prefix}-{name}.png"
        await page.screenshot(path=PROOF/file,animations="disabled")
        shots.append([file,overflow])
        assert not overflow,overflow
    async def open_plan():
        await page.locator('[data-v3-page="advanced"]').click()
        await action('classification').click()
        await page.locator('[data-v3-kind="classification"] article').wait_for()
    async def undo():
        await page.get_by_role('button',name=t("撤销上次主题调整","Undo last assignment batch")).click()
        await page.get_by_role('button',name=t("撤销上次主题调整","Undo last assignment batch")).wait_for(state='hidden')
        await action('generate-preview').wait_for()
    try:
        await page.route("**/*",route)
        before = state()
        await page.goto('http://localhost/')
        await page.locator('.mem-stat-badge').first.filter(has_not_text='—').wait_for()
        if scale:
            await open_plan()
            search=page.locator('article input[type=search]')
            await search.wait_for()
            data=await page.evaluate('''async()=> {
                const frame=()=>new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
                const n=()=>document.querySelectorAll('.mv3-content article *').length;
                const nodes=n(), el=document.querySelector('article input[type=search]');
                const times=[];
                for (const value of ['Record 93','', 'Record 938','']) {
                    const start=performance.now();
                    el.value=value;el.dispatchEvent(new Event('input',{bubbles:true}));
                    await frame();times.push(Math.round(performance.now()-start));
                }
                return {nodes,times};
            }''')
            assert await page.locator('.mv3-log').count()==20
            await page.get_by_role('button',name=t('下一页','Next'),exact=True).click()
            await page.get_by_text('21–40',exact=True).wait_for()
            await search.fill('Record 938')
            await page.locator('.mv3-log').filter(has_text='Record 938').wait_for()
            assert await page.locator('.mv3-log').count()==1
            await search.clear()
            await page.get_by_text('1–20',exact=True).wait_for()
            assert state()==before and not posts and not model.await_count and not errors
            data.update(browser=browser.version,api=api,calls=model.await_count,cross_page_search=True)
            (PROOF/f'{prefix}-scale.json').write_text(json.dumps(data,indent=2),encoding='utf8')
            print(prefix,data,api,flush=True)
            return
        await action('correct').click()
        await page.get_by_label(t("单独调整主题","Edit topics separately")).check()
        await page.locator('input[list="me-topics"]').first.fill(sport)
        await page.get_by_role('button',name=t('添加关联','Add related topic')).click()
        await page.locator('input[list="me-topics"]').last.fill(related)
        await shot("edit")
        await action("save").click()
        await page.locator('.mem-cat-badge').filter(has_text=related).first.wait_for()
        assert state()[0]==before[0] and state()[1]!=before[1]
        await shot('saved')
        await open_plan()
        await undo()
        assert state()[:2]==before[:2] and posts==['membership','undo'] and model.await_count==0
        before = state()
        await page.locator('[data-v3-page="facts"]').click()
        await page.locator('.mem-cat-badge').filter(has_text=t('日常','Routine')).first.wait_for()
        await page.locator('.mem-stat-badge').first.filter(has_not_text='—').wait_for()
        assert not await page.locator('.mem-cat-badge').filter(has_text=related).count()
        await shot('single-undo')
        await open_plan()
        await action('generate-preview').wait_for()
        await shot('estimate')
        assert model.await_count==0
        await action('generate-preview').click()
        await page.get_by_text(t("模型漏分","Some assignments"),exact=False).first.wait_for()
        await page.get_by_role('button',name=t('确认发送剩余项','Send remaining items')).wait_for()
        assert model.await_count==1 and state()==before
        await shot('partial')
        await page.reload()
        await page.locator('.mem-stat-badge').first.filter(has_not_text='—').wait_for()
        await open_plan()
        assert model.await_count==1
        await page.get_by_role('button',name=t('确认发送剩余项','Send remaining items')).click()
        await action('apply-preview').wait_for()
        assert state()==before and model.await_count==2
        assert [len(json.loads(a.kwargs['prompt'])['facts']) for a in model.await_args_list]==[2,1]
        await shot('preview')
        await page.locator('article summary').click()
        await page.locator('.mv3-log').last.scroll_into_view_if_needed()
        await shot('destinations')
        await action('apply-preview').click()
        await page.get_by_role('button',name=t('撤销上次主题调整','Undo last assignment batch')).wait_for()
        assert state()[1]!=before[1] and state()[0]==before[0]
        await undo()
        assert state()[:2]==before[:2] and model.await_count==2
        await shot('undo')
        before = state()
        model.return_value = 'not valid JSON'
        await action('generate-preview').click()
        await page.get_by_text(t('可能已计费','Charges may apply'),exact=False).first.wait_for()
        await action('generate-preview').wait_for()
        await shot('failure')
        await page.reload()
        await page.locator('.mem-stat-badge').first.filter(has_not_text='—').wait_for()
        await open_plan()
        assert model.await_count==3 and state()==before
        model.return_value = json.dumps({'groups':{sport:[1,2]}})
        await action('generate-preview').click()
        await action('apply-preview').wait_for()
        assert state()==before and model.await_count==4
        await shot('recovered')
        await page.get_by_role('button', name=t('丢弃预览','Discard preview')).click()
        await page.get_by_text(t('预览已丢弃','Preview discarded'),exact=True).wait_for()
        await action('generate-preview').wait_for()
        assert state()==before and model.await_count==4
        assert posts==['membership','undo','generate','generate','apply','undo','generate','generate','cancel']
        fixture.m._cfg['v3_page_chars']=2
        await open_plan()
        await page.get_by_text(t('单页放不下','Page too small'),exact=False).first.wait_for()
        assert not await action('generate-preview').count()
        await page.locator('article .mv3-warn').last.scroll_into_view_if_needed()
        await shot('capacity')
        fixture.m._cfg['v3_page_chars']=32000
        await open_plan()
        await action('generate-preview').wait_for()
        assert model.await_count==4 and state()==before
        assert all(row[2]==200 for row in api),api
        assert not errors,errors
        report=dict(browser=browser.version,locale=locale,viewport=[width,900],
                    transport="ASGI synthetic profile, mock model, offline",
                    posts=posts,model_calls=model.await_count,api=api,shots=shots,
                    estimated_without_generation=True,resume_page_sizes=[2,1],
                    no_retry_after_reload=True,discard_kept_catalog=True,capacity_blocked_and_recovered=True,
                    errors=errors,preview_unchanged=True,undo_restored=True)
        (PROOF/f'{prefix}.json').write_text(json.dumps(report,indent=2),encoding='utf8')
        print(prefix, posts, shots, flush=True)
    except Exception:
        print(prefix, errors, posts, api, (await page.locator('body').inner_text())[:550], flush=True)
        await page.screenshot(path=PROOF/f'{prefix}-debug.png')
        raise
    finally:
        await page.close()
        while fixture._cleanups:
            fn,args,kw=fixture._cleanups.pop()
            value=fn(*args,**kw)
            if asyncio.iscoroutine(value):
                await value


async def main():
    async with async_playwright() as pw:
        browser=await pw.chromium.launch(args=['--disable-background-networking','--disable-sync'])
        for locale in ('zh','en'):
            for width in (340,1080):
                if not set(sys.argv[1:])-{'scale'} or f'{locale}-{width}' in sys.argv:
                    await exercise(browser,locale,width)
        await browser.close()


if __name__=='__main__':
    asyncio.run(main())
