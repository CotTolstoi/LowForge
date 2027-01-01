// Fills in the model form of web/app.js in a small fake page built from web/index.html. Prints what each case would save.
const fs=require('fs'),vm=require('vm');
const [html,code]=JSON.parse(fs.readFileSync(0,'utf8'));
function page() {
  const nodes={};
  const make=()=>{const on={};return {value:'',textContent:'',innerHTML:'',dataset:{},options:[],classList:{toggle(){}},setAttribute(){},insertAdjacentHTML(){},showModal(){},close(){},querySelector:make,
    addEventListener(type,f){(on[type]??=[]).push(f);},fire(type){const e={target:this,preventDefault(){}};(on[type]||[]).forEach(f=>f(e));return this['on'+type]?.(e);}};};
  const get=s=>nodes[s]??=make();
  for(const id of ['model-form','project-form','login-form']){
    const body=html.slice(html.indexOf(`<form id="${id}"`)).split('</form>')[0],elements={namedItem:n=>elements[n]||null};
    for(const m of body.matchAll(/<(input|select|textarea)\b([^>]*)>/g)){
      const name=m[2].match(/name="([^"]+)"/)?.[1];if(!name)continue;
      const e=elements[name]=make();e.type=m[2].match(/type="([^"]+)"/)?.[1]||m[1];e.defaultValue=m[2].match(/ value="([^"]*)"/)?.[1]||'';e.defaultChecked=/ checked/.test(m[2]);
      if(m[1]==='select'){e.options=[...body.slice(m.index).split('</select>')[0].matchAll(/<option value="([^"]*)"([^>]*)>/g)].map(o=>({value:o[1],dataset:{keyEnv:o[2].match(/data-key-env="([^"]+)"/)?.[1]}}));e.defaultValue=e.options[0].value;Object.defineProperty(e,'selectedOptions',{get:()=>e.options.filter(o=>o.value===e.value)});}
    }
    const form=get('#'+id);form.elements=elements;form.reset=()=>{for(const e of Object.values(elements))if(e.type){e.value=e.defaultValue;e.checked=e.defaultChecked;}};form.reset();
  }
  let saved;
  class FormData{constructor(form){this.form=form;}*[Symbol.iterator](){for(const [name,e] of Object.entries(this.form.elements))if(e.type&&(e.type!=='checkbox'||e.checked))yield [name,e.value];}}
  const context=vm.createContext({console,FormData,URLSearchParams,setInterval(){},location:{hash:'',pathname:'/'},history:{replaceState(){}},sessionStorage:{getItem:()=>''},
    document:{querySelector:get,querySelectorAll:()=>[],addEventListener(){},body:make()},fetch:async(path,options)=>{saved=JSON.parse(options.body);return {ok:true,json:async()=>({})};}});
  vm.runInContext(code,context);
  const form=get('#model-form'),set=(name,value,type)=>{form.elements[name].value=value;form.elements[name].fire(type);};
  return {open:record=>vm.runInContext('openModel',context)(record),pick:v=>set('preset',v,'change'),server:v=>set('base',v,'change'),key:v=>set('key',v,'input'),set,save:async()=>{await form.onsubmit({preventDefault(){},target:form});return saved;}};
}
const STRATA='http://127.0.0.1:47831/v1',DEEPSEEK='https://api.deepseek.com/v1',OPENAI='https://api.openai.com/v1',OLLAMA='http://127.0.0.1:11434/v1';
const cases={
  deepseek:p=>{p.open();p.pick(DEEPSEEK);p.key('sk-1');},
  key_first:p=>{p.open();p.key('sk-1');p.pick(DEEPSEEK);},
  proxy:p=>{p.open();p.server('http://127.0.0.1:4000/v1');p.key('sk-1');},
  only_key:p=>{p.open();p.key('sk-1');},
  anthropic_only:p=>{p.open();p.key('sk-ant-1');},
  anthropic_key:p=>{p.open();p.pick(OPENAI);p.key('sk-ant-1');},
  changed_mind:p=>{p.open();p.pick(OPENAI);p.pick(DEEPSEEK);},
  deepseek_to_openai:p=>{p.open();p.pick(DEEPSEEK);p.pick(OPENAI);},
  back_to_local:p=>{p.open();p.pick(OPENAI);p.pick(OLLAMA);},
  own_values:p=>{p.open();p.set('max_input_tokens','30000','change');p.set('key_env','MY_KEY','change');p.pick(OPENAI);},
  own_default_value:p=>{p.open();p.set('max_input_tokens','16000','change');p.pick(OPENAI);},
  existing_strata_sk:p=>{p.open({id:'s1',name:'Strata',base:STRATA,model:'q',max_output:4096,context_chars:48000,max_input_tokens:16000});p.key('sk-ant-1');},
  existing_local_128k:p=>{p.open({id:'l1',name:'Local',base:'http://127.0.0.1:8000/v1',model:'q',max_output:4096,context_chars:384000,max_input_tokens:128000});p.server('http://127.0.0.1:8001/v1');}};
(async()=>{const result={};for(const [name,steps] of Object.entries(cases)){const p=page();steps(p);result[name]=await p.save();}console.log(JSON.stringify(result));})();
