"""仅用 web/ 静态文件和内存中的章节。需要 Playwright 和本机 Chrome 或 Edge。"""
from __future__ import annotations

import os
import unittest
from pathlib import Path
from urllib.parse import urlsplit

try:
    from playwright.sync_api import sync_playwright
except ImportError:
    sync_playwright = None


WEB = Path(__file__).resolve().parents[1] / "web"
FAKE = """
window.recordings = [];
window.Audio = class extends EventTarget {
  constructor() {
    super();
    this.currentTime = 0; this.duration = 5; this.paused = true;
    window.currentPlayer = this;
  }
  play() { this.paused = false; recordings.push(this.src); return Promise.resolve(); }
  pause() { this.paused = true; }
  finish() { this.currentTime = 5; this.pause(); this.dispatchEvent(new Event('ended')); }
};
const silent = location.search.includes('silent');
const gallery = location.search.includes('gallery');
const lineIds = location.search.includes('long') ? Array.from({length:80}, (_, i) => i + 1) : [1,2,3];
const catalog = ['A', 'B'].map((id, i) => ({
  category: '活动剧情', chapter: '测试故事', groupId: 'example', id, title: id,
  seq: i, total: 2, langs: ['zh'], hasMedia: gallery, hasScene: true, hasAudio: !silent,
  audioStatus: silent ? null : {count: i ? 2 : 3, total: 3}
}));
const pick = !!localStorage.getItem("pick");
if (pick) for (const e of catalog) { e.hasAudio = e.hasScene = false; e.audioStatus = null; }
window.progress = () => JSON.parse(localStorage.getItem('progress') || '{"scenes":{}}');
window.terrastory = {
  mode: 'electron', apiBase: () => location.origin, boot: async () => ({catalog, canDownload:pick, textOnly:pick, stats:{}, progress:progress()}),
  scene: async id => ({
    ok: true, id, lines:lineIds.map(i=>({id:String(i), zh:id+i,
      spk_zh:gallery && i===3 ? '后续角色' : '测试角色'})),
    audio: silent || pick ? null : {items:(id==='A' ? [1,2,3] : [1,2]).map(i=>({
      key:String(i),file:i+'.wav',speaker:i===1 ? '旁白' : '灯下的人',text:id+'的秘密'+i
    }))}
  }),
  media: async id => ({lines: [1, 2, 3].flatMap(i => [
    {type:'media',media:{type:'image',resource:'assets/avg/images/'+id+i+'.png'}},
    {type:'media',media:{type:'music',loop:'assets/audio/music/test/'+id+i+'.mp3'}},
    {id:String(i),type:'dialogue'}
  ])}),
  progressSet: async (id, v) => {
    const all = progress();
    all.scenes[id] = {...v, at:Date.now()};
    localStorage.setItem('progress',JSON.stringify(all));
  },
  audioUrl: (id, file) => id+'/'+file
};
if (location.search.includes('releases')) {
  const records = [
    ['old','孤星',1660000000,1], ['new','新活动',1760000000,3],
    ['mid','新故事集',1720000000,2], ['missing','新收录',0,4]
  ].map(([id,chapter,publishedAt,catalogOrder]) => ({
    id, groupId:id, chapter, title:'首章', category:id==='mid'?'故事集':'活动剧情',
    publishedAt,catalogOrder,hasScene:false,hasMedia:false
  }));
  if (location.search.includes('legacy')) records.forEach(e => delete e.publishedAt);
  window.terrastory.boot=async()=>({catalog:records,canDownload:true,textOnly:true,
    progress:{scenes:{old:{at:900},mid:{at:100}}}});
}
if (location.search.includes('partial')) {
  const entries = Array.from({length:24}, (_, i) => ({...catalog[0],
    id:'ak_'+(i+1), title:'第'+(i+1)+'章', seq:i, total:24, hasScene:i===17,
    hasMedia:i===17 && !location.search.includes('none')
  }));
  const scenes = location.search.includes('old') ? {ak_2:{line:9,at:1624000000000}} : {};
  window.navHistory = [];
  window.calls = [];
  const api = window.terrastory, scene = api.scene;
  api.boot = async () => ({catalog:entries, canDownload:true, textOnly:true, stats:{}, progress:{scenes}});
  api.nav = async url => navHistory.push(url);
  api.scene = async id => { calls.push('scene '+id); return scene(id); };
  api.media = async id => { calls.push('media '+id); return {lines:[]}; };
}
"""


@unittest.skipIf(sync_playwright is None, "需要 playwright")
class OfflineReaderTests(unittest.TestCase):
    def setUp(self):
        manager = sync_playwright().start()
        self.addCleanup(manager.stop)
        exe = next((str(p) for p in (
            Path(os.getenv("PROGRAMFILES", "")) / "Google/Chrome/Application/chrome.exe",
            Path(os.getenv("PROGRAMFILES(X86)", "")) / "Microsoft/Edge/Application/msedge.exe",
            Path(manager.chromium.executable_path),
        ) if p.is_file()), None)
        if not exe:
            self.skipTest("没有找到测试浏览器")
        browser = manager.chromium.launch(executable_path=exe, headless=True,
                                           args=["--disable-gpu", "--mute-audio"])
        self.addCleanup(browser.close)
        self.page = browser.new_page()
        self.errors = []
        self.page.on("pageerror", lambda exc: self.errors.append(str(exc)))
        self.page.set_default_timeout(5000)
        self.page.route("**/*", self.asset)
        self.page.add_init_script(FAKE)

    def tearDown(self):
        self.assertEqual(self.errors, [])

    @staticmethod
    def asset(route):
        url = urlsplit(route.request.url)
        path = (WEB / url.path.lstrip("/")).resolve()
        if url.hostname == "test.invalid" and path.is_relative_to(WEB) and path.is_file():
            route.fulfill(path=path)
        else:
            route.abort()

    def open_chapter(self, chapter):
        self.page.evaluate("id => location.hash = '#/read/' + id", chapter)
        self.page.wait_for_function("id => document.querySelector('.line-text')?.textContent === id+'1'", arg=chapter)

    def test_cutin_moves_with_its_face_and_clears_when_reused(self):
        # 原生浏览器画布。只用两个色块模拟素材，检查裁切坐标、表情覆盖与复用。
        page = self.page
        page.set_content('<div id="slot" style="position:absolute;width:18px;height:18px"></div>')
        page.add_script_tag(path=str(WEB / "sim/sim-faces.js"))
        page.evaluate("""() => {
          const tile = color => {
            const c = document.createElement('canvas');
            c.width = c.height = 32;
            const ctx = c.getContext('2d');
            ctx.fillStyle = color;
            ctx.fillRect(0,0,32,32);
            return c.toDataURL();
          };
          const body = tile('#113355'), patch = tile('#774422');
          const NativeImage = window.Image;
          window.Image = class extends NativeImage {
            set src(url) { super.src = url === '/characters/a/2.png' ? patch : url; }
          };
          const f = window.TerraStoryFaces;
          f.index({ a: { groups:[{ mode:'face_overlay', base:'a/a', faceRect:{ x:8,y:8,w:6,h:6 } }],
                    array:[{ name:'v', group:0, face:'a/2' }] } }, '/');
          window.testBody = body;
          f.cutin(document.querySelector('#slot'), f.tag('v',body), 32,32,-3,-5);
        }""")
        page.wait_for_function("""() => document.querySelector('#slot canvas')
            ?.getContext('2d').getImageData(10,10,1,1).data[0] === 119""")
        page.locator('#slot').evaluate("el => { el.style.backgroundPosition = '-8px -10px'; }")
        page.wait_for_function("""() => {
            const s = document.querySelector('#slot canvas').style;
            return s.left === '-8px' && s.top === '-10px';
        }""")
        page.locator('#slot').evaluate("el => TerraStoryFaces.cutin(el,window.testBody,32,32,0,0)")
        self.assertEqual(page.locator('#slot canvas').count(), 0)
        self.assertIn("data:image/png", page.locator('#slot').evaluate("el => el.style.backgroundImage"))

    def test_detail_stage_shortcut_keeps_reading_primary(self):
        p = self.page
        p.goto("https://test.invalid/index.html?silent&partial#/story/ak_1")
        actions = p.locator(".ss-banner .ss-actions")
        read = actions.locator(".primary")
        self.assertEqual(read.inner_text(), "开始阅读")
        read.focus()
        p.keyboard.press("Tab")
        shortcut = actions.get_by_role("button", name="观看本章演出")
        self.assertTrue(shortcut.evaluate("b=>b===document.activeElement"))
        p.keyboard.press("Enter")
        self.assertEqual(p.evaluate("new URL(navHistory[0]).searchParams.get('scene')"), "ak_18")
        self.assertEqual(p.evaluate("calls"), ["media ak_18"])
        read.click()
        self.assertEqual(p.locator(".line-text").first.inner_text(), "ak_181")
        p.goto("https://test.invalid/index.html?silent&partial&none#/story/ak_1")
        self.assertNotIn("演出", actions.inner_text())

    def test_detail_old_progress_focuses_local_stage_before_playing(self):
        p = self.page
        p.set_viewport_size({"width": 414, "height": 736})
        p.goto("https://test.invalid/index.html?silent&partial&old#/story/ak_1")
        actions = p.locator(".ss-banner .ss-actions")
        self.assertEqual(actions.locator(".primary").inner_text(), "下载本章并阅读")
        shortcut = actions.get_by_role("button", name="定位已下载演出")
        self.assertTrue(shortcut.evaluate("b=>b.getBoundingClientRect().bottom<=innerHeight"))
        shortcut.focus()
        p.keyboard.press("Enter")
        self.assertEqual(p.evaluate("navHistory"), [])
        row = p.locator(".ss-row").nth(17)
        button = row.get_by_role("button", name="演出", exact=True)
        self.assertTrue(button.evaluate("b=>b===document.activeElement && b.getBoundingClientRect().bottom<=innerHeight"))
        p.keyboard.press("Enter")
        self.assertEqual(p.evaluate("new URL(navHistory[0]).searchParams.get('scene')"), "ak_18")
        self.assertEqual(p.evaluate("calls"), ["media ak_18"])
        self.assertIsNone(p.evaluate("localStorage.getItem('progress')"))

    def test_shelf_orders_by_release_and_keeps_progress_separate(self):
        p = self.page
        for query in ["?releases", "?releases&legacy"]:
            p.goto("https://test.invalid/index.html" + query)
            p.wait_for_selector(".ss-banner h1")
            self.assertEqual(p.locator(".ss-banner h1").inner_text(), "新收录")
            self.assertEqual(p.locator(".ss-tabs [aria-pressed=true]").inner_text(), "最近更新")
            self.assertEqual(p.locator(".ss-card strong").all_text_contents(), ["新活动", "新故事集", "孤星"])
            self.assertEqual(p.locator(".ss-art > svg").count(), 4)
            self.assertEqual(p.locator("#navSetup").count(), 1)
            self.assertNotIn("1970", p.locator("#view").inner_text())
            p.get_by_role("button", name="最近阅读").click()
            self.assertEqual(p.locator(".ss-card strong").all_text_contents(), ["孤星", "新故事集"])

    def mock_generation(self, saved):
        p = self.page
        chapters = [{"id": key, "title": key, "hasScene": saved} for key in ("A", "B")]
        group = {"title": "测试故事", "chapters": chapters}
        status = {"canBrowse": True, "dubReady": False, "reading": {"total": 2, "count": 2 if saved else 0},
                  "items": [{"key": k, "ready": False} for k in ("assets", "indexes", "runtime", "voices", "model")]}
        p.route("**/api/setup/status*", lambda r: r.fulfill(json=status))
        p.route("**/api/catalog", lambda r: r.fulfill(json={"categories": [{"title": "活动剧情", "groups": [group]}]}))
        p.route("**/api/jobs?*", lambda r: r.fulfill(json={"jobs": []}))

        def cast(route):
            key = route.request.url.rsplit("/", 1)[-1]
            route.fulfill(json={"sceneId": key, "title": key, "total": 0, "usedVoices": [], "speakers": []})

        p.route("**/api/cast/*", cast)

    def test_generation_navigation_before_first_download(self):
        p = self.page
        self.mock_generation(False)
        p.goto("https://test.invalid/index.html?releases")
        p.evaluate("localStorage.setItem('pick', '1')")
        p.wait_for_selector(".ss-banner")
        p.locator('[data-nav="gen"]').click()
        p.locator("#empty").get_by_text("去目录选章", exact=True).click()
        p.wait_for_selector(".ss-banner")
        p.locator('[data-nav="gen"]').click()
        p.wait_for_selector("#dubSetup")
        self.assertEqual(urlsplit(p.url).path, "/gen.html")
        p.locator("#dubSetup").click()
        p.wait_for_selector("#dubKit")
        self.assertTrue(p.url.startswith("https://test.invalid/setup.html?plan=dub"))

    def test_reader_pins_downloaded_chapter_and_legacy_generation_link(self):
        p = self.page
        self.mock_generation(True)
        p.goto("https://test.invalid/index.html?partial&old#/read")
        p.wait_for_selector(".line-text")
        self.assertTrue(p.url.endswith("#/read/ak_18"))
        before = p.evaluate("history.length")
        p.locator('[data-nav="read"]').click()
        self.assertTrue(p.url.endswith("#/read/ak_18"))
        self.assertEqual(p.evaluate("history.length"), before)
        p.evaluate("localStorage.setItem('pick', '1')")
        p.goto("https://test.invalid/index.html#/gen/A")
        self.assertEqual(p.locator(".panel-id").inner_text(), "A")
        self.assertTrue(p.url.endswith("/gen.html#/gen/A"))

    def test_generation_keeps_latest_selection(self):
        p = self.page
        self.mock_generation(True)
        p.goto("https://test.invalid/gen.html")
        p.wait_for_selector('.tree-chap[data-id="B"]')
        # 让 A 的请求等 B 已显示后再完成，避免依赖机器速度。
        p.evaluate("""() => {
            const original = window.fetch;
            let release;
            const gate = new Promise(done => { release = done; });
            window.fetch = async (url, opts) => {
                const response = await original(url, opts);
                if (url.endsWith('/api/cast/A')) await gate;
                return response;
            };
            const pending = __tsGen.select('A');
            window.finishA = () => { release(); return pending; };
        }""")
        p.locator('.tree-chap[data-id="B"]').click()
        self.assertEqual(p.locator(".panel-id").inner_text(), "B")
        p.evaluate("finishA()")
        self.assertEqual(p.locator(".panel-id").inner_text(), "B")
        self.assertTrue(p.locator("#dubSetup").get_attribute("href").endswith("#/gen/B"))
        p.locator("#chapQ").fill("B")
        p.locator('[data-page="gen"]').click()
        self.assertEqual(p.locator("#chapQ").input_value(), "B")
        self.assertTrue(p.url.endswith("/gen.html#/gen/B"))

    def test_search_navigation_before_first_download(self):
        p = self.page
        p.add_init_script("localStorage.setItem('pick', '1')")
        chapters = [
            {"id": "B", "title": "第十章", "tag": "CW-ST-10", "hasScene": False},
            {"id": "A", "title": "阴云密布", "tag": "CW-ST-1 · 幕间", "hasScene": False},
        ]
        catalog = {"categories": [{"title": "活动剧情", "groups": [{"title": "孤星", "chapters": chapters}]}]}
        p.route("**/api/catalog", lambda route: route.fulfill(json=catalog))
        requests = []
        p.on("request", lambda r: requests.append(r.url) if "/api/search" in r.url else None)
        p.goto("https://test.invalid/index.html")
        p.wait_for_selector(".ss-banner")
        p.locator('[data-nav="search"]').click()
        p.wait_for_selector("#results .search-empty")
        self.assertTrue(p.url.startswith("https://test.invalid/search.html"))
        p.locator("#q").fill("cw-st-1")
        p.wait_for_selector("a.result")
        self.assertEqual(p.locator(".result-title").all_text_contents(), ["阴云密布", "第十章"])
        p.locator('[data-page="search"]').click()
        self.assertEqual(p.locator("#q").input_value(), "cw-st-1")
        p.locator("a.result").first.click()
        p.get_by_role("button", name="下载本章并阅读").wait_for()
        self.assertTrue(p.url.endswith("#/read/A"))
        p.goto("https://test.invalid/index.html#/search?q=孤星")
        p.wait_for_selector("a.result")
        self.assertEqual(p.locator("#q").input_value(), "孤星")
        self.assertEqual(p.locator("a.result").count(), 2)
        p.locator("#langFilter").select_option("en")
        p.wait_for_selector("#results .search-empty")
        self.assertEqual(requests, [])

    def test_search_combines_local_review_and_missing_chapters(self):
        p = self.page
        group = {"title": "故事", "chapters": [
            {"id": "A", "title": "上篇", "hasScene": True},
            {"id": "B", "title": "下篇", "hasScene": False},
        ]}
        catalog = {"categories": [{"title": "活动剧情", "groups": [group]}]}
        p.route("**/api/catalog", lambda r: r.fulfill(json=catalog))
        p.route("**/api/search/status", lambda r: r.fulfill(json={"ready": True, "docs": 3}))
        hit = {"chapterId": "A", "title": "上篇", "line": 1, "snippet": "故事", "dubbed": True}
        p.route("**/api/search?*", lambda r: r.fulfill(json={"results": [hit], "matched": 1, "tookMs": 1}))
        p.goto("https://test.invalid/search.html#/search?q=故事")
        p.wait_for_selector("a.result")
        self.assertEqual(p.locator(".result-title").all_text_contents(), ["上篇", "下篇"])
        self.assertEqual(p.locator("#qstat").inner_text(), "本地 1 处 · 目录 1 章")
        self.assertEqual(p.locator("a.result").first.get_attribute("href"), "index.html#/read/A?line=1&review=1")
        p.locator("#dubbedOnly").check()
        p.wait_for_function("document.querySelectorAll('a.result').length === 1")
        self.assertEqual(p.locator(".result-title").inner_text(), "上篇")

    def test_stage_empty_then_local(self):
        p = self.page
        p.goto("https://test.invalid/index.html?partial&none#/play")
        self.assertEqual(p.locator(".ss-stage-hero .primary").inner_text(), "下载首章演出")
        self.assertEqual(p.locator(".pl-row").count(), 0)
        p.get_by_role("button", name="选择章节").click()
        self.assertEqual(p.locator("#nav [aria-current=page]").inner_text(), "演出")
        p.get_by_text("返回演出", exact=True).click()
        p.wait_for_selector(".ss-stage-hero")
        p.goto("https://test.invalid/index.html?partial#/play")
        self.assertEqual(p.locator(".ss-stage-hero .primary").inner_text(), "观看演出")
        p.locator("#plq").fill("不存在的章节")
        self.assertTrue(p.locator("#plEmpty").is_visible())
        p.locator("#plq").fill("ak_18")
        self.assertFalse(p.locator("#plEmpty").is_visible())
        p.locator(".pl-row").click()
        self.assertEqual(p.evaluate("new URL(navHistory[0]).searchParams.get('scene')"), "ak_18")

    def test_switch_and_resume(self):
        p = self.page
        p.goto("https://test.invalid/index.html#/read/A")
        p.get_by_text("连播全章", exact=True).click()
        self.assertIsNone(p.evaluate("new URL(__tsSimHostUrl('A')).searchParams.get('voice')"))
        p.evaluate("currentPlayer.finish()")
        self.open_chapter("B")
        p.get_by_text("连播全章", exact=True).click()
        p.evaluate("currentPlayer.finish()")
        self.assertEqual(p.evaluate("recordings"), ["A/1.wav", "A/2.wav", "B/1.wav", "B/2.wav"])
        self.open_chapter("A")
        self.open_chapter("B")
        self.assertEqual(p.locator(".line.is-active").get_attribute("data-i"), "1")
        p.locator(".album-link").click()
        self.assertIn("第 2 句", p.locator(".ss-quote").inner_text())
        p.wait_for_selector(".ss-status")
        self.assertEqual(p.locator(".ss-status").all_text_contents(), ["已配齐", "部分配音 · 2/3"])
        p.locator(".ss-actions button[aria-pressed]").click()
        p.locator(".ss-back").click()
        p.get_by_role("button", name="我的收藏", exact=True).click()
        self.assertEqual(p.locator(".ss-card").count(), 1)
        p.reload()
        p.locator(".ss-actions .primary").click()
        p.wait_for_function("recordings.length > 0")
        self.assertEqual(p.evaluate("recordings"), ["B/2.wav"])

    def test_scroll_resume_without_audio(self):
        p = self.page
        p.goto("https://test.invalid/index.html?silent&long#/read/A")
        p.locator('.line[data-i="40"]').evaluate("row => row.scrollIntoView({block: 'center'})")
        p.wait_for_function("Number(document.querySelector('.line.is-active')?.dataset.i) > 30")
        selected = p.locator(".line.is-active").get_attribute("data-i")
        self.open_chapter("B")
        self.open_chapter("A")
        p.wait_for_function("document.querySelector('.line.is-active')?.getBoundingClientRect().top < innerHeight")
        self.assertEqual(p.locator(".line.is-active").get_attribute("data-i"), selected)
        self.assertEqual(p.evaluate("recordings"), [])
        self.assertEqual(p.evaluate("new URL(__tsSimHostUrl('A')).searchParams.get('voice')"), "none")

    def test_review_preserves_progress_until_explicit_resume(self):
        p = self.page
        p.goto("https://test.invalid/index.html#/read/A")
        p.locator('.line[data-i="1"]').click()
        before = p.evaluate("localStorage.getItem('progress')")
        p.goto("https://test.invalid/index.html#/read/B?line=2&review=1")
        p.locator(".reader-review").wait_for()
        self.assertEqual(p.locator(".line.is-active").get_attribute("data-i"), "2")
        p.locator('.line[data-i="0"]').click()
        self.assertEqual(p.evaluate("recordings.at(-1)"), "B/1.wav")
        self.assertEqual(p.evaluate("localStorage.getItem('progress')"), before)
        p.get_by_role("link", name="回到上次阅读").click()
        p.get_by_text("A2", exact=True).first.wait_for()
        self.assertEqual(p.locator(".line.is-active").get_attribute("data-i"), "1")
        p.goto("https://test.invalid/index.html#/read/B?line=1&review=1")
        p.get_by_role("button", name="从这里继续").click()
        self.assertEqual(p.evaluate("location.hash"), "#/read/B")
        p.reload()
        self.assertEqual(p.locator(".line.is-active .line-text").inner_text(), "B2")
        self.assertEqual(p.locator(".reader-review").count(), 0)

    def test_chapter_sample_hides_unread_speaker_and_text(self):
        p = self.page
        p.goto("https://test.invalid/index.html#/read/A")
        p.locator(".album-link").click()
        sample = p.locator(".ss-choice .ss-sample")
        p.locator(".ss-row").last.scroll_into_view_if_needed()
        sample.nth(1).wait_for()
        for button in sample.all():
            self.assertEqual(button.get_attribute("title"), "本章配音")
            self.assertEqual(button.get_attribute("aria-label"), "试听 本章配音")
        sample.last.click()
        self.assertEqual(p.evaluate("recordings.at(-1)"), "B/2.wav")
        self.assertEqual(sample.last.get_attribute("aria-label"), "停止播放 本章配音")
        self.open_chapter("A")
        p.locator('.line[data-i="1"]').click()
        p.locator(".album-link").click()
        p.locator(".ss-row").last.scroll_into_view_if_needed()
        sample.nth(1).wait_for()
        self.assertIn("灯下的人", sample.first.get_attribute("title"))
        self.assertIn("A的秘密2", sample.first.get_attribute("aria-label"))
        self.assertEqual(sample.last.get_attribute("title"), "本章配音")

    def test_review_returns_to_latest_text_after_stage_playback(self):
        p = self.page
        p.goto("https://test.invalid/index.html?silent#/read/B")
        p.locator(".line.is-active").wait_for()
        self.open_chapter("A")
        p.locator('.line[data-i="1"]').click()
        read_at = p.evaluate("progress().scenes.A.readAt")
        self.assertIsInstance(read_at, int)
        p.evaluate("""Object.assign(window.terrastory, {
            locator: async () => ({}), sfx: async () => ({cues:[]}),
            progressGet: async id => progress().scenes[id],
            media: async () => ({available:true,lines:[{id:'1',type:'dialogue'}]})
        }) && true""")
        # 两章都切换到经典演出，B 的演出时间最新，上次阅读仍停在 A 的第 2 句。
        for chapter in ("A", "B"):
            p.evaluate("id => location.hash = '#/play/' + id", chapter)
            p.wait_for_function("id => progress().scenes[id].mode === 'play'", arg=chapter)
        self.assertEqual(p.evaluate("progress().scenes.A.readAt"), read_at)
        before = p.evaluate("localStorage.getItem('progress')")
        p.goto("https://test.invalid/index.html?silent#/read/B?line=2&review=1")
        resume = p.get_by_role("link", name="回到上次阅读")
        self.assertEqual(resume.get_attribute("href"), "#/read/A")
        self.assertEqual(p.evaluate("localStorage.getItem('progress')"), before)
        resume.click()
        p.get_by_text("A2", exact=True).first.wait_for()
        self.assertEqual(p.locator(".line.is-active .line-text").inner_text(), "A2")

    def test_reader_end_unlocks_last_line_only_on_manual_scroll(self):
        p = self.page
        p.goto("https://test.invalid/index.html?silent&long#/read/A?line=78")
        p.locator('.line.is-active[data-i="78"]').wait_for()
        p.wait_for_function("scrollY + innerHeight >= document.documentElement.scrollHeight - 2")
        self.assertEqual(p.evaluate("progress().scenes.A.readThrough"), 78)
        p.locator('.line[data-i="40"]').evaluate("row => row.scrollIntoView({block:'center'})")
        p.wait_for_function("progress().scenes.A.line < 50")
        p.keyboard.press("End")
        p.wait_for_function("progress().scenes.A.readThrough === 79")
        self.assertEqual(p.evaluate("progress().scenes.A.line"), int(p.locator(".line.is-active").get_attribute("data-i")))
        before = p.evaluate("localStorage.getItem('progress')")
        p.goto("https://test.invalid/index.html?silent&long#/read/B?review=1")
        p.locator(".reader-review").wait_for()
        p.keyboard.press("End")
        p.wait_for_function("Number(document.querySelector('.line.is-active')?.dataset.i) > 65")
        self.assertEqual(p.evaluate("localStorage.getItem('progress')"), before)

    def test_cast_gallery_and_music_stop_at_read_line(self):
        p = self.page
        p.route("tstory://local/**", lambda route: route.fulfill(content_type="image/svg+xml",
                body='<svg xmlns="http://www.w3.org/2000/svg" width="4" height="4"></svg>'))
        p.goto("https://test.invalid/index.html?gallery#/read/A")
        p.locator('.line[data-i="1"]').click()
        p.locator('.line[data-i="0"]').click()  # 回到前一句不会重新锁住已读过的台词。
        before = p.evaluate("localStorage.getItem('progress')")
        p.locator(".album-link").click()
        p.get_by_role("button", name="登场人物", exact=True).click()
        p.locator(".ss-actor").first.wait_for()
        self.assertEqual(p.locator(".ss-actor strong").all_text_contents(), ["测试角色"])
        p.locator(".ss-recall").click()
        self.assertEqual(p.locator(".ss-spoken").all_text_contents(), ["A1", "A2"])
        self.assertNotIn("A3", p.locator(".ss-quote-list").inner_text())
        p.locator(".ss-quote-list .ss-sample").last.click()
        self.assertEqual(p.evaluate("recordings.at(-1)"), "A/2.wav")
        p.get_by_role("button", name="关闭", exact=True).click()
        p.get_by_role("button", name="剧情插画", exact=True).click()
        p.locator(".ss-t2 button").first.wait_for()
        self.assertEqual(p.locator(".ss-t2 button").count(), 2)
        p.get_by_role("button", name="音乐", exact=True).click()
        p.locator(".ss-song").first.wait_for()
        self.assertEqual(p.locator(".ss-song strong").all_text_contents(), ["A1", "A2"])
        p.get_by_role("button", name="显示全部", exact=True).click()
        p.locator(".ss-song").nth(5).wait_for()
        p.get_by_role("button", name="登场人物", exact=True).click()
        p.get_by_text("后续角色", exact=True).wait_for()
        p.locator(".ss-recall").last.click()
        p.locator(".ss-quote-list a").last.click()
        p.locator(".reader-review").wait_for()
        self.assertEqual(p.locator(".line.is-active .line-text").inner_text(), "B3")
        self.assertEqual(p.evaluate("localStorage.getItem('progress')"), before)

    def test_first_launch_and_chapter_download(self):
        p = self.page
        calls = []
        def download(route):
            if route.request.method == "POST":
                data = route.request.post_data_json
                calls.append(data)
                return route.fulfill(json={"jobId": "demo", "what": data["what"]})
            return route.fulfill(json={"id": "demo", "status": "done"})
        p.route("**/api/setup/**", download)
        p.goto("https://test.invalid/welcome.html")
        p.evaluate("localStorage.setItem('pick', '1')")
        p.locator("#welcomeCatalog").click()
        p.wait_for_selector(".ss-banner")
        self.assertEqual(calls, [{"what": "catalog"}])
        p.get_by_role("button", name="故事详情", exact=True).click()
        p.wait_for_selector(".ss-status")
        self.assertEqual(p.locator(".ss-status").all_text_contents(), ["正文未下载"] * 2)
        p.locator(".ss-links button").last.click()
        p.wait_for_selector(".line.is-active")
        self.assertEqual(calls[-1], {"what": "chapter", "sceneId": "B"})
        self.assertEqual(p.locator(".line.is-active .line-text").inner_text(), "B1")
        p.locator(".album-link").click()
        p.wait_for_selector(".ss-status")
        self.assertEqual(p.locator(".ss-status").all_text_contents(), ["正文未下载", "正文已下载"])

    def test_enter_while_indexing_and_repair_without_model(self):
        p = self.page
        calls = []
        status = {"canRead": False, "canBrowse": False, "ready": False, "disk": {"free": 1000000},
                  "reading": {"key": "reading", "ready": False, "count": 0, "total": 2},
                  "items": [{"key": k, "ready": False, "bytes": 0} for k in ("assets", "indexes", "model")]}
        job = {"what": "reading", "id": "demo", "status": "running", "items": {
            "reading": {"status": "done"}, "indexes": {"status": "running", "unit": "steps",
                                                       "total": 2, "done": 1, "phase": "拼音索引"}}}
        def manage(route):
            if route.request.method == "POST":
                data = route.request.post_data_json
                calls.append(data)
                return route.fulfill(json={"jobId": "demo", "what": data["what"]})
            return route.fulfill(json=status if route.request.url.endswith("/status") else job)
        p.route("**/api/setup/**", manage)
        p.goto("https://test.invalid/setup.html")
        p.locator("#btnAll").click()
        p.get_by_text("先进入阅读", exact=True).wait_for()
        self.assertIn("1 / 2 步", p.locator("#liveStats").inner_text())
        self.assertEqual(calls[0], {"what": "reading", "force": False})
        status.update(canRead=True, canBrowse=True)
        status["reading"].update(count=2, ready=True)
        for item in status["items"][:2]:
            item["ready"] = True
        job["status"] = "done"
        p.locator("#btnCheck").wait_for()
        p.locator("input[value=core]").check()
        with p.expect_request("**/api/setup/start"):
            p.locator("#btnCheck").click()
        self.assertEqual(calls[-1], {"what": "core", "force": True})

    def test_dub_plan_does_not_install_other_assets(self):
        p = self.page
        calls = []
        status = {"reading": {"ready": False, "total": 24, "count": 1}, "canBrowse": True,
                  "items": [{"key": k, "bytes": 0, "ready": k == "model", "estBytes": 500}
                            for k in ("assets", "indexes", "runtime", "model", "voices")],
                  "engine": {"key": "glm", "title": "GLM-TTS", "managed": False}}

        def manage(route):
            if route.request.method == "POST":
                calls.append(route.request.post_data_json["what"])
                return route.fulfill(json={"jobId": "demo", "what": calls[-1]})
            job = {"id": "demo", "status": "running", "items": {"runtime": {
                "status": "running", "total": 10, "done": 4, "phase": "下载运行环境"}}}
            return route.fulfill(json=status if route.request.url.endswith("/status") else job)

        p.route("**/api/setup/**", manage)
        p.goto("https://test.invalid/setup.html?plan=dub")
        p.get_by_text("1 / 3 项已就绪", exact=True).wait_for()
        p.locator("#btnAll").click()
        p.get_by_text("先进入阅读", exact=True).wait_for()
        self.assertEqual(calls, ["dub"])
        self.assertTrue(p.locator("#removeRuntime").is_hidden())

    def test_empty_voice_library(self):
        p = self.page
        p.goto("https://test.invalid/index.html?silent#/")
        self.assertEqual(p.locator(".ss-banner h1").inner_text(), "测试故事")
        p.get_by_role("button", name="故事详情", exact=True).click()
        p.wait_for_selector(".ss-status")
        self.assertEqual(p.locator(".ss-status").all_text_contents(), ["未配音", "未配音"])
        self.assertEqual(p.locator(".ss-generate").first.get_attribute("href"), "#/gen/A")
        self.assertEqual(p.locator(".ss-sample").count(), 0)
        p.get_by_role("button", name="登场人物", exact=True).click()
        p.get_by_text("已读部分暂无", exact=False).wait_for()
        p.get_by_role("button", name="显示全部", exact=True).click()
        p.locator(".ss-tags a").last.click()
        p.wait_for_selector(".line.is-active")
        self.assertEqual(p.locator(".line.is-active .line-text").inner_text(), "B1")
        self.assertEqual(p.locator(".reader-review").count(), 1)
        self.assertIsNone(p.evaluate("localStorage.getItem('progress')"))
        self.assertEqual(p.evaluate("recordings"), [])


if __name__ == "__main__":
    unittest.main()
