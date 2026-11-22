/* Optional browser smoke test. Set PLAYWRIGHT_MODULE and PLAYWRIGHT_CHROMIUM_EXECUTABLE to enable it. */
'use strict';
const fs = require('node:fs');
const path = require('node:path');

async function main() {
  let chromium;
  try {
    ({chromium} = require(process.env.PLAYWRIGHT_MODULE || 'playwright'));
  } catch (_error) {
    console.log('SKIP browser E2E: Playwright is not installed.');
    return;
  }
  const executablePath = process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE;
  if (executablePath && !fs.existsSync(executablePath)) {
    throw new Error('Configured browser executable does not exist.');
  }
  const resolvedExecutable=executablePath||chromium.executablePath();
  if(!fs.existsSync(resolvedExecutable)){
    console.log('SKIP browser E2E: Playwright browser executable is not installed.');
    return;
  }
  const browser = await chromium.launch({headless:true, executablePath:resolvedExecutable});
  try {
  const page = await browser.newPage({acceptDownloads:true, viewport:{width:1440,height:1000}});
  const errors=[];
  page.on('pageerror',error=>errors.push(error.message));
  page.on('console',message=>{if(message.type()==='error')errors.push(message.text());});
  const html=fs.readFileSync(path.join(__dirname,'..','web','index.html'),'utf8')
    .replace(/<script[^>]*src=["']\/?app\.js["'][^>]*><\/script>/i,'');
  const css=fs.readFileSync(path.join(__dirname,'..','web','app.css'),'utf8');
  const app=fs.readFileSync(path.join(__dirname,'..','web','app.js'),'utf8')
    .replace("let token = new URLSearchParams(location.hash.slice(1)).get('token') || sessionStorage.getItem('lowforge-token') || '';",
             "let token = 'ui-e2e-token';");
  const diagnostic={format_version:1,lowforge_version:'test',runs:{runs:0},run_statuses:{},privacy:'No prompts, logs, model/provider IDs, credentials, or filesystem paths included.'};
  const run={id:'run-001',project:'project-1',status:'awaiting_approval',created:1792497600,step:1,calls:1,changed:['src/app.js'],
    publication_warnings:['Possible secret: src/app.js:4'],verification:{fast:{label:'Швидкі',status:'passed',current:true}},
    model_metrics:{models:{'model-profile-1':{calls:1}}},usage:{input_tokens:100,output_tokens:25},
    project_config:{max_steps:5,max_calls:10,command_sandbox:'none',publish_approval:true,mcp_servers:[]},
    plan:['Revised step'],replans:[{step:2,reason:'The first verification failed.',previous_plan:['Original step'],plan:['Revised step']}],events:[]};
  const state={version:'test',models:[{id:'model-profile-1',name:'Fixture model',model:'fixture-v1',context_chars:4096,max_input_tokens:1200,enabled:true,roles:['code']}],projects:[{id:'project-1',name:'Demo',root:'local',goal:'Test',commands:'python -B -m unittest'}],
    runs:[{id:run.id,project:run.project,status:run.status,created:run.created}],active:run.id,data_dir:'local'};
  const pageHtml=html.replace(/<link[^>]*href=["']\/app\.css["'][^>]*>/i,'')
    .replace('</head>',`<style>${css}</style></head>`);
  await page.route('http://lowforge.test/**',route=>route.fulfill({status:200,contentType:'text/html',
    body:pageHtml}));
  await page.goto('http://lowforge.test/');
  await page.evaluate(({state,diagnostic,run})=>{
    window.__publicationRequests=[];
    window.fetch=async(url,options={})=>{if(String(url).startsWith('/api/publication'))window.__publicationRequests.push(JSON.parse(options.body));return {ok:true,json:async()=>String(url).startsWith('/api/state')?state:
      String(url).startsWith('/api/run')?{run,events:[]} :String(url).startsWith('/api/diff')?{diff:'--- a/src/app.js\n+++ b/src/app.js\n+const ready = true;\n'}:diagnostic};};
    window.__downloadClicks=[];
    window.URL.createObjectURL=blob=>{window.__downloadBlob=blob;return 'blob:ui-e2e';};
    window.HTMLAnchorElement.prototype.click=function(){window.__downloadClicks.push({href:this.href,filename:this.download});};
  },{state,diagnostic,run});
  await page.addScriptTag({content:app});
  await page.locator('#workspace').waitFor({state:'visible'});
  if ((await page.locator('#connection').textContent()).trim()!=='Сервер працює') {
    throw new Error('Dashboard did not finish loading.');
  }
  const unlabeledControls=await page.locator('button:visible, input:visible:not([type="hidden"]), select:visible, textarea:visible').evaluateAll(nodes=>nodes.filter(node=>{
    if(node.getAttribute('aria-label')||node.getAttribute('aria-labelledby')||node.labels?.length)return false;
    return !(node.matches('button')&&(node.innerText||node.value||node.title).trim());
  }).map(node=>node.outerHTML.slice(0,160)));
  if(unlabeledControls.length)throw new Error('Visible form controls lack accessible names: '+unlabeledControls.join(' | '));
  await page.locator('#new-project').click();
  if(await page.locator('#project-dialog').getAttribute('aria-labelledby')!=='project-dialog-title'||!(await page.locator('#project-dialog').evaluate(dialog=>dialog.contains(document.activeElement))))throw new Error('Project dialog lacks an accessible name or initial focus.');
  await page.keyboard.press('Escape');
  await page.locator('#nav-models').click();
  await page.locator('#add-model').click();
  if(await page.locator('#model-dialog').getAttribute('aria-labelledby')!=='model-dialog-title'||!(await page.locator('#model-dialog').evaluate(dialog=>dialog.contains(document.activeElement))))throw new Error('Model settings dialog lacks an accessible name or initial focus.');
  await page.keyboard.press('Escape');
  await page.locator('#nav-work').click();
  if(await page.locator('#publish-review').isHidden())throw new Error('Publication approval summary did not render.');
  if(!(await page.locator('#publish-permissions').textContent()).includes('OS-пісочниці'))throw new Error('Execution permission summary did not render.');
  if(!(await page.locator('#publish-files').textContent()).includes('src/app.js')||!(await page.locator('#publish-warnings').textContent()).includes('Possible secret'))throw new Error('Changed files or publication warnings did not render.');
  const contextText=await page.locator('#publish-context').textContent();
  if(!contextText.includes('Fixture model')||!contextText.includes('4096 символів')||!contextText.includes('100 вхідних'))throw new Error('Model context and usage did not render.');
  await page.locator('#publish-diff').click();
  const diffSelected=await page.locator('.tabs [data-tab="diff"]').evaluate(element=>element.classList.contains('selected'));
  const diffText=await page.locator('#output').textContent();
  if(!diffSelected||!diffText.includes('const ready'))throw new Error(`Publication diff preview did not render: selected=${diffSelected}; output=${diffText.slice(0,160)}`);
  await page.locator('#diff-filter').fill('src/app.js');
  await page.waitForFunction(()=>document.querySelector('#output').textContent.includes('const ready'));
  await page.locator('#diff-filter').fill('file-that-does-not-exist');
  await page.waitForFunction(()=>document.querySelector('#output').textContent.includes('Немає змінених файлів'));
  await page.locator('#diff-filter').fill('');
  await page.waitForFunction(()=>document.querySelector('#output').textContent.includes('const ready'));
  const diffTab=page.locator('[role="tab"][data-tab="diff"]');
  if(await diffTab.getAttribute('tabindex')!=='0'||await page.locator('[role="tab"][data-tab="log"]').getAttribute('tabindex')!=='-1')throw new Error('Tab list does not use roving keyboard focus.');
  await diffTab.focus();
  await page.keyboard.press('ArrowRight');
  const escalationsTab=page.locator('[role="tab"][data-tab="escalations"]');
  if(await escalationsTab.getAttribute('aria-selected')!=='true'||await escalationsTab.getAttribute('tabindex')!=='0')throw new Error('Arrow-key tab navigation did not update selection and focus.');
  await page.keyboard.press('Home');
  if(await page.locator('[role="tab"][data-tab="log"]').getAttribute('aria-selected')!=='true')throw new Error('Home did not move to the first tab.');
  await page.locator('#approve-publish').click();
  await page.locator('#reject-publish').click();
  const requests=await page.evaluate(()=>window.__publicationRequests);
  if(requests.length!==2||requests[0].approve!==true||requests[1].approve!==false)throw new Error('Publication approval actions were not sent correctly.');
  await page.locator('[data-tab="plan"]').click();
  const planText=await page.locator('#output').textContent();
  if(!planText.includes('The first verification failed.')||!planText.includes('Original step')||!planText.includes('Revised step')) {
    throw new Error('Replanning history did not render in the plan panel.');
  }
  await page.locator('[data-tab="log"]').click();
  if(await page.locator('#run-list .run-row').count()!==1)throw new Error('Run history did not render.');
  await page.locator('#run-filter').fill('run-001');
  if(await page.locator('#run-list .run-row').count()!==1)throw new Error('Run history ID filter failed.');
  await page.locator('#run-filter').fill('not-found');
  if((await page.locator('#run-list').textContent()).includes('За фільтром запусків не знайдено.')===false) {
    throw new Error('Run history empty state did not render.');
  }
  await page.locator('#run-filter').fill('Очікує вашого рішення');
  if(await page.locator('#run-list .run-row').count()!==1)throw new Error('Localized run status filter failed.');
  const runDate=await page.locator('#run-list .run-row span').nth(1).textContent();
  await page.locator('#run-filter').fill(runDate);
  if(await page.locator('#run-list .run-row').count()!==1)throw new Error('Displayed run date filter failed.');
  await page.locator('#run-filter').fill('');
  const screenshot=path.join(__dirname,'..','validation','ui-e2e-dashboard.png');
  fs.mkdirSync(path.dirname(screenshot),{recursive:true});
  await page.screenshot({path:screenshot,fullPage:true});
  await page.locator('#diagnostics-data').click();
  const trigger=await page.evaluate(async()=>({click:window.__downloadClicks[0],data:await window.__downloadBlob.text()}));
  const exported=JSON.parse(trigger.data);
  if(trigger.click?.filename!=='lowforge-diagnostics.json' || exported.format_version!==1 || exported.privacy!==diagnostic.privacy) {
    throw new Error('Diagnostics download did not contain the expected privacy-safe JSON.');
  }
  if(errors.length)throw new Error('Browser console errors: '+errors.join(' | '));
  console.log('PASS browser E2E: approval summary, permission text, approve/reject actions, diff file filter, accessible keyboard tabs, replanning history, run filter and diagnostics download rendered without console errors.');
  } finally { await browser.close(); }
}

main().catch(error=>{console.error(error.stack||String(error));process.exitCode=1;});
