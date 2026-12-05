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
print(json.dumps(dict(shell=shell, ready=search.render(**ready),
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
      if (url.pathname === '/do') {
        const form = new URLSearchParams(route.request().postData());
        if (form.get('cmd') === 'search') {
          const data = JSON.parse(form.get('data'));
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
    await field.fill('沙丘');
    await submit.click();
    await page.locator('#media_cards').getByText('沙丘', {exact: true}).waitFor();
    assert.equal(await field.inputValue(), '沙丘');
    assert.deepEqual(searches, ['A & B #2', '沙丘']);

    landing = 'setup';
    await page.reload();
    await page.getByText('暂无可搜索的站点', {exact: true}).waitFor();
    await capture('no-sites.png');
    await page.getByRole('link', {name: '索引器设置'}).click();
    await page.getByRole('heading', {name: '索引器', exact: true}).waitFor();
    assert.deepEqual(errors, []);
    console.log('PASS: first visit, blank input, keyboard search, empty result, mobile retry, results and setup navigation.');
  } finally {
    await browser.close();
  }
})().catch(error => {console.error(error); process.exitCode = 1;});
