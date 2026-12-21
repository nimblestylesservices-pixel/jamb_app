const {test} = require('node:test');
const assert = require('node:assert/strict');
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const html = fs.readFileSync('static/index.html', 'utf8');
const js = fs.readFileSync('static/app.js', 'utf8');
const key = 'utme-practice-v1';
const config = {weeks:[{label:'Week 1',subjects:{Physics:[]}}],current_week:'Week 1',seconds:60,max_subjects:4,access_code_required:false};
const json = (data, status=200) => ({ok:status>=200&&status<300,status,json:async()=>data});
const wait = async fn => {for(let i=0;i<100;i++){if(fn()) return;await new Promise(r=>setTimeout(r,10))}throw Error('Timed out waiting for UI')};
function create(state, fetch, online=true){
  const dom=new JSDOM(html,{url:'https://example.test/',runScripts:'outside-only'});
  const w=dom.window;
  w.localStorage.setItem(key, JSON.stringify(state));
  Object.defineProperty(w.navigator,'onLine',{value:online,writable:true,configurable:true});
  w.fetch=fetch;w.confirm=()=>true;w.alert=()=>{};
  w.eval(js);
  return w;
}
const quiz = () => ({id:'quiz-1',week:'Week 1',seconds:60,questions:Array.from({length:5},(_,i)=>({subject:'Physics',question:'Question '+i,options:['A','B','C','D']})),answers:Array(5).fill(null),index:0,deadline:Date.now()+60000,finished:false});

test('teacher session controls remain accessible even when class reports fail',async()=>{
  let session={open:false,code:null};
  const w=create({student:{name:'Student',code:'ABC234'}},async (url,opts={})=>{
    if(url==='/api/config')return json(config);
    if(url==='/api/teacher/session/open'){session={open:true,code:'NEW234'};return json(session)}
    if(url==='/api/teacher/session')return json(session);
    if(url==='/api/teacher')return json({detail:'Reports unavailable'},503);
    throw Error(url);
  });
  try{
    await wait(()=>w.document.querySelector('#teacher-signin'));
    w.document.querySelector('#teacher-signin').click();
    assert.ok(w.document.querySelector('#password'));
    w.document.querySelector('#password').value='teacher';
    w.document.querySelector('#loginform').dispatchEvent(new w.SubmitEvent('submit',{bubbles:true,cancelable:true,submitter:w.document.querySelector('#loginform button')}));
    await wait(()=>w.document.querySelector('#open-session'));
    assert.match(w.document.querySelector('#teacher-content').textContent,/Reports unavailable/);
    w.document.querySelector('#open-session').click();
    await wait(()=>w.document.querySelector('.session-code strong')?.textContent==='NEW234');
    assert.ok(w.document.querySelector('#close-session'));
  }finally{w.close()}
});

test('early submission requires the word SUBMIT and saves unanswered questions offline',async()=>{
  let submissions=0;
  const w=create({student:{name:'Student',code:'ABC234'},quiz:quiz()},async (url,opts={})=>{
    if(url==='/api/config')return json(config);
    if(url.endsWith('/submit')){submissions++;return json({week:'Week 1',subjects:{Physics:[1,5]},review:[]})}
    throw Error(url);
  },false);
  try{
    w.document.querySelector('[name=answer][value="1"]').click();
    w.document.querySelector('#submit-early').click();
    assert.ok(w.document.querySelector('#confirm-submit').disabled);
    w.document.querySelector('#cancel-submit').click();
    assert.equal(JSON.parse(w.localStorage.getItem(key)).quiz.finished,false);
    w.document.querySelector('#submit-early').click();
    const word=w.document.querySelector('#submit-word');word.value='submit';word.dispatchEvent(new w.Event('input',{bubbles:true}));
    w.document.querySelector('#submit-confirm-form').dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));
    let saved=JSON.parse(w.localStorage.getItem(key));
    assert.equal(saved.quiz.finished,true);assert.deepEqual(saved.quiz.answers,[1,null,null,null,null]);assert.equal(submissions,0);
    w.navigator.onLine=true;w.dispatchEvent(new w.Event('online'));
    await wait(()=>w.document.body.textContent.includes('Well done'));
    assert.equal(submissions,1);saved=JSON.parse(w.localStorage.getItem(key));assert.equal(saved.quiz,undefined);
  }finally{w.close()}
});

test('submit and sign out waits for server acknowledgement before clearing the student',async()=>{
  let submissions=0;
  const w=create({student:{name:'Student',code:'ABC234'},quiz:quiz()},async url=>{
    if(url==='/api/config')return json(config);
    if(url.endsWith('/submit')){submissions++;if(submissions===1)throw Error('Network error');return json({week:'Week 1',subjects:{Physics:[0,5]},review:[]})}
    throw Error(url);
  });
  try{
    w.document.querySelector('#submit-signout').click();
    const word=w.document.querySelector('#submit-word');word.value='SUBMIT';word.dispatchEvent(new w.Event('input',{bubbles:true}));
    w.document.querySelector('#submit-confirm-form').dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));
    await wait(()=>w.document.querySelector('#error')?.textContent.includes('Could not send'));
    let saved=JSON.parse(w.localStorage.getItem(key));assert.equal(saved.quiz.finished,true);assert.equal(saved.quiz.signOutAfterSubmit,true);assert.equal(saved.student.code,'ABC234');
    w.document.querySelector('#retry').click();
    await wait(()=>w.document.body.textContent.includes('you have been signed out'));
    saved=JSON.parse(w.localStorage.getItem(key));assert.equal(saved.student,undefined);assert.equal(saved.quiz,undefined);
  }finally{w.close()}
});


test('the final Submit button requires confirmation but ordinary Next does not',async()=>{
  const q=quiz();q.index=3;q.answers=[0,1,2,null,null];
  const w=create({student:{name:'Student',code:'ABC234'},quiz:q},async url=>{
    if(url==='/api/config')return json(config);
    if(url.endsWith('/submit'))return json({week:'Week 1',subjects:{Physics:[0,5]},review:[]});
    throw Error(url);
  },false);
  try{
    w.document.querySelector('#next').click();
    assert.equal(JSON.parse(w.localStorage.getItem(key)).quiz.index,4);
    assert.equal(w.document.querySelector('#submit-dialog'),null);
    w.document.querySelector('#next').click();
    assert.ok(w.document.querySelector('#submit-dialog'));
    assert.ok(w.document.querySelector('#confirm-submit').disabled);
    w.document.querySelector('#cancel-submit').click();
    assert.equal(JSON.parse(w.localStorage.getItem(key)).quiz.finished,false);
  }finally{w.close()}
});
