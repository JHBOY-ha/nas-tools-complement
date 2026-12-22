/* Offline resource-search flow. Run with node tests/test_resource_search_ui.js. */
const assert = require('node:assert/strict');
const {spawnSync} = require('node:child_process');
const fs = require('node:fs');
const path = require('node:path');
const {webkit} = require('playwright');

const root = path.resolve(__dirname, '..');
const rendered = spawnSync('python3', ['-c', `
import json
from jinja2 import Environment, FileSystemLoader

env = Environment(loader=FileSystemLoader('web/templates'), autoescape=True)
env.filters['hash'] = str
shell = env.get_template('navigation.html').render(
    GoPage='search', SiteFavicons={}, TMDBFlag=True, CustomScriptCfg={},
    UserPris=['我的媒体库', '探索', '资源搜索', '站点管理'], UserName='测试用户')
search = env.get_template('search.html')
ready = dict(Count=0, Results={}, SiteDict={'one': {}, 'two': {}})
query = 'A & B #2'
site = env.get_template('site/site.html')
site_fields = dict(BuiltinSearch=True, RuleGroups={}, DownloadSettings={}, CookieCloudCfg={}, CookieUserInfoCfg={})
print(json.dumps(dict(shell=shell, ready=search.render(**ready),
    site=site.render(Sites=[], **site_fields),
    saved=site.render(Sites=[dict(id=1, name='example.org', pri=1, web_search=True, search_mode='web',
                                  signurl='https://example.org/')], **site_fields),
    legacy=site.render(Sites=[dict(id=2, name='签到站', pri=1, signin_enable=True,
                                   signurl='https://example.org/member/checkin.php?mode=daily')], **site_fields),
    edited=site.render(Sites=[dict(id=2, name='签到站', pri=2, signin_enable=True,
                                   signurl='https://example.org/member/checkin.php?mode=daily')], **site_fields),
    miss=search.render(**ready, SearchQuery=query, SearchMessage=query + ' 未检索到任何资源'),
    found=search.render(Count=1, Results={'沙丘': dict(key='1', filter={}, torrent_dict=[])},
        SiteDict=ready['SiteDict'], SearchQuery='沙丘'),
    setup=search.render(Count=0, Results={}, SiteDict={}, CanConfigureIndexer=True, CanManageSites=True))))
`], {cwd: root, encoding: 'utf8'});
assert.equal(rendered.status, 0, rendered.stderr);
const fixtures = JSON.parse(rendered.stdout);
const evidence = process.env.TEST_ARTIFACT_DIR;

(async () => {
  const browser = await webkit.launch({headless: true,
    ...(process.env.WEBKIT_PATH ? {executablePath: process.env.WEBKIT_PATH} : {})});
  try {
    const page = await browser.newPage({viewport: {width: 1440, height: 850}, reducedMotion: 'reduce'});
    const searches = [], errors = [];
    let landing = 'ready';
    const updates = [];
    const advanced = [];
    page.on('pageerror', error => errors.push(error.message));
    await page.route('**/*', route => {
      const url = new URL(route.request().url());
      if (url.hostname !== 'resource.test') return route.abort();
      const html = body => route.fulfill({contentType: 'text/html; charset=utf-8', body});
      if (url.pathname === '/') return html(fixtures.shell);
      if (url.pathname === '/search') {
        const id = url.searchParams.get('search_id');
        if (id) assert.equal(url.searchParams.get('s'), searches.at(-1));
        return html(fixtures[id || landing]);
      }
      if (url.pathname === '/indexer') return html('<h2>索引器</h2>');
      if (url.pathname === '/site') return html([fixtures.site, fixtures.saved, fixtures.legacy, fixtures.edited][updates.length]);
      if (url.pathname === '/do') {
        const form = new URLSearchParams(route.request().postData());
        if (form.get('cmd') === 'get_indexers') {
          return route.fulfill({json: {code: 0, indexers: [
            {id: 'one', name: '同名站', source_id: '1234567890abcdef'},
            {id: 'two', name: '同名站', source_id: 'fedcba0987654321'},
          ]}});
        }
        if (form.get('cmd') === 'get_filterrules') return route.fulfill({json: {code: 0, ruleGroups: []}});
        if (form.get('cmd') === 'test_site') {
          const params = JSON.parse(form.get('data'));
          assert.equal(params.id, 1);
          if (params.keyword === '沙丘') return route.fulfill({json: {code: 0, count: 2, msg: ''}});
          return route.fulfill({json: {code: -1, stage: '搜索', msg: '站点返回 HTTP 403'}});
        }
        if (form.get('cmd') === 'get_site') {
          if (JSON.parse(form.get('data')).id === '2') {
            return route.fulfill({json: {code: 0, site: {id: 2, name: '签到站', pri: 1, uses: ['Q'],
              signurl: 'https://example.org/member/checkin.php?mode=daily',
              web_search: null, legacy_search: false, cookie: 'fixture=1'}}});
          }
          return route.fulfill({json: {code: 0, site: {id: 1, name: 'example.org', pri: 1, uses: [],
            signurl: 'https://example.org/', web_search: true}}});
        }
        if (form.get('cmd') === 'update_site') {
          const data = JSON.parse(form.get('data'));
          if (data.site_signurl === 'https://duplicate.test') {
            return route.fulfill({json: {code: 400, msg: '该网址已添加，请编辑已有站点'}});
          }
          updates.push(data);
          return route.fulfill({json: {code: true}});
        }
        if (form.get('cmd') === 'search') {
          const data = JSON.parse(form.get('data'));
          if (data.filters) advanced.push(data.filters);
          searches.push(data.search_word);
          const hit = data.search_word === '沙丘';
          return route.fulfill({json: {code: hit ? 0 : 1, search_id: hit ? 'found' : 'miss'}});
        }
        return route.fulfill({json: {code: 0, value: 0, tasks: []}});
      }
      if (url.pathname.startsWith('/static/')) {
        const file = path.join(root, 'web', url.pathname);
        if (fs.existsSync(file)) return route.fulfill({path: file});
      }
      return route.fulfill({status: 404, body: ''});
    });
    await page.goto('http://resource.test/');
    const form = page.getByRole('search', {name: '资源搜索'});
    const field = form.getByRole('searchbox', {name: '电影或电视剧名称'});
    const clear = form.getByRole('button', {name: '清空搜索词'});
    const submit = form.getByRole('button', {name: '搜索资源'});
    await form.waitFor();
    async function capture(name) {
      if (!evidence) return;
      fs.mkdirSync(evidence, {recursive: true});
      // 片段插入后还有淡入过渡，截图应记录用户最终看到的页面。
      await page.waitForFunction(() => !document.querySelector('#nprogress') &&
        getComputedStyle(document.getElementById('page_content')).opacity === '1');
      await page.screenshot({path: path.join(evidence, name)});
    }
    await capture('desktop.png');
    assert.equal(await clear.isVisible(), false);
    await field.fill('   ');
    await submit.click();
    assert.equal(await field.evaluate(input => input.validity.valid), false);
    await field.fill('  A & B #2  ');
    await field.press('Enter');
    await page.getByText('A & B #2 未检索到任何资源', {exact: true}).waitFor();
    assert.equal(await field.inputValue(), 'A & B #2');

    await page.setViewportSize({width: 375, height: 812});
    assert.ok(await submit.isVisible());
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await capture('mobile.png');
    await clear.click();
    assert.equal(await field.inputValue(), '');
    assert.ok(await field.evaluate(input => document.activeElement === input));
    assert.equal(await clear.isVisible(), false);
    assert.deepEqual(searches, ['A & B #2']);
    await field.fill('沙丘');
    await submit.click();
    await page.locator('#media_cards').getByText('沙丘', {exact: true}).waitFor();
    assert.equal(await field.inputValue(), '沙丘');
    assert.deepEqual(searches, ['A & B #2', '沙丘']);
    await capture('results.png');

    landing = 'setup';
    await page.reload();
    await page.getByText('暂无可搜索的站点', {exact: true}).waitFor();
    await capture('no-sites.png');
    await page.getByRole('link', {name: '索引器设置'}).click();
    await page.getByRole('heading', {name: '索引器', exact: true}).waitFor();

    await page.setViewportSize({width: 1280, height: 820});
    await page.reload();
    await page.getByRole('link', {name: '站点维护', exact: true}).click();
    await page.getByRole('link', {name: '新增站点', exact: true}).click();
    const modal = page.locator('#modal-site');
    await modal.waitFor();
    const address = modal.locator('#site_signurl');
    const save = modal.locator('#add_or_edit_site_btn');
    assert.equal(await address.inputValue(), '');
    assert.ok(await modal.locator('#site_web_search').isChecked());
    assert.equal(await modal.locator('#site_rssurl').isVisible(), false);
    await address.fill('duplicate.test');
    await save.click();
    await modal.getByText('该网址已添加，请编辑已有站点').waitFor();
    await address.fill('example.org');
    await modal.getByText('订阅', {exact: true}).click();
    await save.click();
    assert.ok(await modal.locator('#site_rssurl.is-invalid').isVisible());
    await modal.getByText('订阅', {exact: true}).click();
    await modal.locator('#site_advanced summary').click();
    await capture('add-site.png');
    await page.setViewportSize({width: 375, height: 812});
    await capture('add-site-mobile.png');
    await save.click();
    await page.getByRole('button', {name: '测试搜索', exact: true}).click();
    const probe = page.locator('#modal-site-search');
    await probe.getByLabel('测试片名').fill('沙丘');
    await probe.getByText('开始测试').click();
    await probe.getByText('资源解析 · 识别到 2 条资源').waitFor();
    await capture('probe.png');
    await probe.getByLabel('测试片名').fill('其他');
    await probe.getByText('开始测试').click();
    await probe.getByText('站点返回 HTTP 403').waitFor();
    assert.ok(await probe.getByText('资源解析 · 未测试').isVisible());
    await probe.getByText('关闭', {exact: true}).click();
    await page.getByTitle('编辑站点').click();
    await modal.getByRole('heading', {name: '编辑站点'}).waitFor();
    assert.equal(updates[0].site_signurl, 'https://example.org');
    assert.equal(updates[0].site_include, '');
    assert.equal(updates[0].site_note.web_search, true);
    await modal.getByText('资源搜索', {exact: true}).click();
    await save.click();
    await modal.waitFor({state: 'hidden'});
    assert.equal(updates[1].site_note.web_search, false);
    await page.setViewportSize({width: 1280, height: 820});
    await page.getByRole('link', {name: '签到站', exact: true}).waitFor();
    await page.getByTitle('编辑站点').click();
    await modal.getByRole('heading', {name: '编辑站点'}).waitFor();
    assert.equal(await modal.locator('#site_web_search').isChecked(), false);
    await modal.locator('#site_pri').selectOption('2');
    await save.click();
    await modal.waitFor({state: 'hidden'});
    await page.locator('.card-header .badge').getByText('2', {exact: true}).waitFor();
    assert.equal(updates[2].site_signurl, 'https://example.org/member/checkin.php?mode=daily');
    assert.equal(updates[2].site_include, 'Q');
    assert.equal(updates[2].site_note.web_search, undefined);
    await page.locator('a[href="javascript:show_search_advanced_modal()"]').click();
    await page.locator('#advanced_search_name').fill('沙丘');
    await page.locator('#advanced_search_site').selectOption({label: '同名站 (two)'});
    await capture('advanced-site.png');
    await page.locator('#search_advanced_btn').click();
    await page.locator('#media_cards').waitFor();
    assert.equal(advanced[0].source_id, 'fedcba0987654321');
    landing = 'ready';
    await page.setViewportSize({width: 320, height: 640});
    await page.goto('http://resource.test/?theme=dark');
    await field.fill('流浪地球 2');
    assert.ok(await clear.isVisible());
    assert.ok(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth));
    await capture('dark.png');
    // macOS WebKit 默认用 Option+Tab 遍历包括按钮在内的所有控件。
    await field.press(process.platform === 'darwin' ? 'Alt+Tab' : 'Tab');
    assert.ok(await clear.evaluate(button => document.activeElement === button));
    await clear.press('Enter');
    assert.equal(await field.inputValue(), '');
    assert.deepEqual(errors, []);
    console.log('PASS: first visit, blank input, keyboard search, empty result, clear and retry, results, setup, site addition, RSS validation, search probe, disable and narrow dark mode.');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
