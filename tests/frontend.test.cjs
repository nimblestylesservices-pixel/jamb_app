const {test} = require('node:test');
const assert = require('node:assert/strict');
const {JSDOM} = require('jsdom');
const fs = require('node:fs');
const html = fs.readFileSync('static/index.html', 'utf8');
const js = fs.readFileSync('static/app.js', 'utf8');
const key = 'utme-practice-v2';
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

test('switch account requires DISCARD before deleting an unfinished offline quiz',async()=>{
  const w=create({student:{name:'Student',code:'ABC234'},quiz:quiz()},async url=>{
    if(url==='/api/config')return json(config);
    throw Error(url);
  },false);
  try{
    assert.equal(w.document.querySelector('#switch-account').hidden,false);
    w.document.querySelector('#switch-account').click();
    assert.ok(w.document.querySelector('#confirm-switch').disabled);
    w.document.querySelector('#cancel-switch').click();
    assert.equal(JSON.parse(w.localStorage.getItem(key)).quiz.finished,false);
    w.document.querySelector('#switch-account').click();
    const input=w.document.querySelector('#discard-word');input.value='discard';input.dispatchEvent(new w.Event('input',{bubbles:true}));
    w.document.querySelector('#switch-form').dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));
    assert.deepEqual(JSON.parse(w.localStorage.getItem(key)),{});
    assert.ok(w.document.querySelector('#code'));
    assert.equal(w.document.querySelector('#switch-account').hidden,true);
  }finally{w.close()}
});

test('old tabs adopt a different account and do not overwrite it after a late submission response',async()=>{
  let resolveSubmit;
  const w=create({student:{name:'Alice',code:'ALICE2'},quiz:quiz()},async url=>{
    if(url==='/api/config')return json(config);
    if(url.endsWith('/submit'))return new Promise(resolve=>{resolveSubmit=resolve});
    throw Error(url);
  });
  try{
    w.document.querySelector('#submit-signout').click();
    const input=w.document.querySelector('#submit-word');input.value='SUBMIT';input.dispatchEvent(new w.Event('input',{bubbles:true}));
    w.document.querySelector('#submit-confirm-form').dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));
    await wait(()=>resolveSubmit);
    const next={student:{name:'Bob',code:'BOB234'},identity:'bob-login'};
    w.localStorage.setItem(key,JSON.stringify(next));
    w.dispatchEvent(new w.StorageEvent('storage',{key,newValue:JSON.stringify(next)}));
    await wait(()=>w.document.body.textContent.includes('Bob'));
    resolveSubmit(json({week:'Week 1',subjects:{Physics:[0,5]},review:[]}));
    await new Promise(r=>setTimeout(r,20));
    const saved=JSON.parse(w.localStorage.getItem(key));
    assert.equal(saved.student.code,'BOB234');assert.equal(saved.identity,'bob-login');
    assert.ok(w.document.body.textContent.includes('Bob'));
  }finally{w.close()}
});

test('a stale tab cannot restore its account when storage already changed',async()=>{
  const w=create({student:{name:'Alice',code:'ALICE2'},quiz:quiz()},async url=>url==='/api/config'?json(config):Promise.reject(Error(url)),false);
  try{
    const next={student:{name:'Bob',code:'BOB234'},identity:'bob-login'};
    // Simulate the small window before a storage event is delivered.
    w.localStorage.setItem(key,JSON.stringify(next));
    w.document.querySelector('[name=answer][value="1"]').click();
    assert.equal(JSON.parse(w.localStorage.getItem(key)).student.code,'BOB234');
    await wait(()=>w.document.body.textContent.includes('Bob'));
  }finally{w.close()}
});


test('legacy quiz progress migrates once and old tabs cannot restore a signed-out account',async()=>{
  const dom=new JSDOM(html,{url:'https://example.test/',runScripts:'outside-only'}),w=dom.window;
  const legacyKey='utme-practice-v1';
  const legacy={student:{name:'Alice',code:'ALICE2'},quiz:quiz()};
  w.localStorage.setItem(legacyKey,JSON.stringify(legacy));
  Object.defineProperty(w.navigator,'onLine',{value:false,writable:true,configurable:true});
  w.fetch=async url=>url==='/api/config'?json(config):Promise.reject(Error(url));w.confirm=()=>true;w.alert=()=>{};
  try{
    w.eval(js);
    assert.equal(JSON.parse(w.localStorage.getItem(key)).quiz.id,'quiz-1');
    assert.equal(w.localStorage.getItem(legacyKey),null);
    w.document.querySelector('#switch-account').click();
    const input=w.document.querySelector('#discard-word');input.value='DISCARD';input.dispatchEvent(new w.Event('input',{bubbles:true}));
    w.document.querySelector('#switch-form').dispatchEvent(new w.Event('submit',{bubbles:true,cancelable:true}));
    // An old, still-open version writes its old data again under the legacy key.
    w.localStorage.setItem(legacyKey,JSON.stringify(legacy));
    assert.deepEqual(JSON.parse(w.localStorage.getItem(key)),{});
    assert.ok(w.document.querySelector('#code'));
  }finally{w.close()}
});

test('practice has no code gate, while test requires one',async()=>{
  let starts=[];
  const current={...config,weeks:[{label:'Week 3',subjects:{Physics:['Measurements']}}],current_week:'Week 3'};
  const w=create({student:{name:'Student',code:'ABC234'}},async(url,opts={})=>{
    if(url==='/api/config')return json(current);
    if(url==='/api/quiz'){starts.push(JSON.parse(opts.body));return json({job_id:'job'})}
    if(url==='/api/quiz/jobs/job')return json({status:'preparing',progress:{prepared:0,total:5,subjects:[]}});
    throw Error(url);
  });
  try{
    await wait(()=>w.document.querySelector('#quiz-mode'));
    w.document.querySelector('.subject input').click();
    w.document.querySelector('#quiz-mode').value='test';w.document.querySelector('#quiz-mode').dispatchEvent(new w.Event('change'));
    w.document.querySelector('#start').click();
    assert.match(w.document.querySelector('#error').textContent,/session code/);assert.equal(starts.length,0);
    w.document.querySelector('#quiz-mode').value='practice';w.document.querySelector('#quiz-mode').dispatchEvent(new w.Event('change'));
    w.document.querySelector('#start').click();await wait(()=>starts.length===1);
    assert.equal(starts[0].mode,'practice');assert.equal(starts[0].session_code,'');
  }finally{w.close()}
});

test('expired offline quiz is removed locally and student sees the warning',async()=>{
  const q=quiz();q.expires_at=new Date(Date.now()-1000).toISOString();
  const w=create({student:{name:'Student',code:'ABC234'},quiz:q},async url=>{
    if(url==='/api/config')return json(config);throw Error(url);
  },false);
  try{
    await wait(()=>w.document.querySelector('#quiz-mode'));
    assert.equal(JSON.parse(w.localStorage.getItem(key)).quiz,undefined);
    assert.match(w.document.body.textContent,/quiz has expired/);
  }finally{w.close()}
});

test('teacher can set a week, Nigeria cutoff, and practice-only mode',async()=>{
  let submitted;
  const w=create({},async (url,opts={})=>{
    if(url==='/api/config')return json(config);
    if(url==='/api/teacher/session')return json({open:false,code:null});
    if(url==='/api/teacher')return json({students:[],weekly:[]});
    if(url==='/api/teacher/weekly/week'){submitted=JSON.parse(opts.body);return json({})}
    if(url==='/api/teacher/weekly')return json({week:'Week 2',weeks:['Week 2','Week 3'],expires_at:'2027-01-02T23:00:00Z',practice_only:true,automatic:false,subjects:[]});
    throw Error(url);
  });
  try{
    w.document.querySelector('[data-tab="teacher"]').click();
    w.document.querySelector('#password').value='teacher';
    w.document.querySelector('#loginform').dispatchEvent(new w.SubmitEvent('submit',{bubbles:true,cancelable:true,submitter:w.document.querySelector('#loginform button')}));
    await wait(()=>w.document.querySelector('#weekly-cutoff'));
    assert.equal(w.document.querySelector('#weekly-cutoff').value,'2027-01-03T00:00');
    assert.equal(w.document.querySelector('#weekly-practice-only').checked,true);
    w.prompt=()=> 'CHANGE';
    w.document.querySelector('#weekly-week').value='Week 3';
    w.document.querySelector('#weekly-cutoff').value='2027-01-10T00:00';
    w.document.querySelector('#weekly-practice-only').checked=false;
    w.document.querySelector('#weekly-apply').click();
    await wait(()=>submitted);
    assert.equal(submitted.week,'Week 3');assert.equal(submitted.cutoff,'2027-01-10T00:00:00+01:00');assert.equal(submitted.practice_only,false);
    await new Promise(resolve=>setTimeout(resolve,50));
  }finally{w.close()}
});

test('students jump across selected subjects, revisit and change answers without resetting the clock',async()=>{
  const q=quiz();q.questions=[{subject:'English',question:'English 1',options:['A','B','C','D']},{subject:'English',question:'English 2',options:['A','B','C','D']},{subject:'Mathematics',question:'Maths 1',options:['A','B','C','D']},{subject:'Mathematics',question:'Maths 2',options:['A','B','C','D']}];
  q.answers=Array(4).fill(null);q.quizDeadline=Date.now()+240000;delete q.deadline;
  const deadline=q.quizDeadline;
  const w=create({student:{name:'Student',code:'ABC234'},quiz:q},async url=>{if(url==='/api/config')return json(config);throw Error(url)},false);
  try{
    assert.match(w.document.querySelector('.question').textContent,/English 1/);
    w.document.querySelector('[name=answer][value="1"]').click();
    assert.ok(w.document.querySelector('[data-question-index="0"]').classList.contains('answered'));
    w.document.querySelector('[data-jump-subject="Mathematics"]').click();
    assert.match(w.document.querySelector('.question').textContent,/Maths 1/);
    w.document.querySelector('[name=answer][value="2"]').click();
    w.document.querySelector('[data-jump-subject="English"]').click();
    assert.equal(w.document.querySelector('[name=answer]:checked').value,'1');
    w.document.querySelector('[name=answer][value="3"]').click();
    let saved=JSON.parse(w.localStorage.getItem(key));
    assert.deepEqual(saved.quiz.answers,[3,null,2,null]);assert.equal(saved.quiz.quizDeadline,deadline);
    w.document.querySelector('[data-jump-subject="Mathematics"]').click();
    w.document.querySelector('[data-question-index="3"]').click();
    w.document.querySelector('#previous').click();
    assert.match(w.document.querySelector('.question').textContent,/Maths 1/);
    assert.equal(JSON.parse(w.localStorage.getItem(key)).quiz.quizDeadline,deadline);
  }finally{w.close()}
});

test('overall timeout submits all current answers once and survives reload',async()=>{
  let calls=0;const q=quiz();q.quizDeadline=Date.now()+300;delete q.deadline;q.answers=[1,null,2,null,null];
  const fetch=async url=>{if(url==='/api/config')return json(config);if(url.endsWith('/submit')){calls++;return json({week:'Week 1',subjects:{Physics:[0,5]},review:[]})}throw Error(url)};
  const w=create({student:{name:'Student',code:'ABC234'},quiz:q},fetch,false);
  let saved;
  try{
    w.document.querySelector('#submit-early').click();
    assert.ok(w.document.querySelector('#submit-dialog'));
    await wait(()=>JSON.parse(w.localStorage.getItem(key)).quiz.finished);
    saved=JSON.parse(w.localStorage.getItem(key));
    assert.equal(saved.quiz.timedOut,true);assert.deepEqual(saved.quiz.answers,[1,null,2,null,null]);assert.equal(calls,0);
    assert.equal(w.document.querySelector('#submit-dialog'),null);
  }finally{w.close()}
  const reloaded=create(saved,fetch,true);
  try{await wait(()=>reloaded.document.body.textContent.includes('Well done'));assert.equal(calls,1)}finally{reloaded.close()}
});

test('new four subject quiz starts with one combined timer',async()=>{
  let questions=Array.from({length:40},(_,i)=>({subject:['English','Maths','Physics','Biology'][Math.floor(i/10)],question:'Question '+i,options:['A','B','C','D']}));
  const w=create({student:{name:'Student',code:'ABC234'},preparing:'job-1'},async url=>{
    if(url==='/api/config')return json(config);
    if(url==='/api/quiz/jobs/job-1')return json({status:'ready',progress:{prepared:40,total:40,subjects:[]},quiz:{id:'combined',week:'Week 1',seconds:60,questions}});
    throw Error(url);
  });
  try{
    await wait(()=>!w.document.querySelector('#begin-quiz')?.classList.contains('hidden'));
    const before=Date.now();w.document.querySelector('#begin-quiz').click();
    await wait(()=>w.document.querySelector('[data-jump-subject="Biology"]'));
    const saved=JSON.parse(w.localStorage.getItem(key)).quiz;
    assert.ok(saved.quizDeadline>=before+40*60000);assert.ok(saved.quizDeadline<=Date.now()+40*60000);assert.equal(saved.deadline,undefined);
  }finally{w.close()}
});
