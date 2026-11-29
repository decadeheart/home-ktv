'use strict';
const assert=require('node:assert/strict'), fs=require('node:fs'), vm=require('node:vm');
function fixture(){
  const elements={};let time=0;
  const make=()=>({hidden:true,value:'auto',children:[],handlers:{},classList:{add(){},remove(){}},addEventListener(n,f){this.handlers[n]=f;},replaceChildren(...children){this.children=children;},append(c){this.children.push(c);}});
  const document={getElementById(id){return elements[id]||(elements[id]=make());},createElement:make,body:make(),head:make()};
  const scope={window:{},document,performance:{now:()=>time},setTimeout:()=>1,clearTimeout(){},setInterval:()=>2,clearInterval(){},URLSearchParams,encodeURIComponent,location:{origin:'https://example.test'}};
  vm.runInNewContext(fs.readFileSync(__dirname+'/../ktv_sync/static/backgrounds.js','utf8'),scope);
  const b=new scope.window.KTVBackdrops(()=>{});
  const c={serverSessionId:'a',trackGeneration:1,trackKey:'song',metadataKey:'name',state:'PLAYING',positionMs:10000,speed:1,visible:true,connected:true,fresh:true};
  const update=(extra={},enabled=true)=>{time+=16;Object.assign(c,extra);b.update(c,enabled,false,'not_found');};
  update();
  const metadata=()=>b.metadata({status:'background',choices:[{provider:'bilibili',id:'BV1Fo4y1T7he',title:'测试'},{provider:'bilibili',id:'BV1tM4y1m7FF',title:'另一个'}]});
  return {b,c,e:elements,update,metadata,scope,advance:ms=>{time+=ms;}};
}
const tests=[];const test=(name,fn)=>tests.push([name,fn]);
test('no results shows network-free ambience',()=>{const {e}=fixture();assert.equal(e.ambientBackdrop.hidden,false);assert.equal(e.relatedVideoPanel.hidden,true);});
test('automatic Bili embed starts muted at phone position',()=>{const {e,metadata}=fixture();metadata();const src=new URL(e.relatedVideoMedia.children[0].src);assert.equal(src.searchParams.get('muted'),'1');assert.equal(src.searchParams.get('autoplay'),'1');assert.equal(src.searchParams.get('t'),'10');});
test('pause and disconnect unload external media; resume recreates',()=>{const {e,metadata,update}=fixture();metadata();update({state:'PAUSED'});assert.equal(e.relatedVideoMedia.children.length,0);update({state:'PLAYING'});assert.equal(e.relatedVideoMedia.children.length,1);update({connected:false});assert.equal(e.relatedVideoMedia.children.length,0);});
test('seek reloads at new position; steady clock retains frame',()=>{const {e,metadata,update}=fixture();metadata();const first=e.relatedVideoMedia.children[0];update({positionMs:10016});assert.equal(e.relatedVideoMedia.children[0],first);update({positionMs:80000});assert.notEqual(e.relatedVideoMedia.children[0],first);assert.equal(new URL(e.relatedVideoMedia.children[0].src).searchParams.get('t'),'80');});
test('old frame errors do not reset the next track',()=>{const {b,e,metadata,update}=fixture();metadata();const old=e.relatedVideoMedia.children[0];update({trackKey:'new',trackGeneration:2});metadata();old.onerror();assert.equal(b.selection,'bilibili:BV1Fo4y1T7he');assert.equal(e.relatedVideoMedia.children.length,1);});
test('off removes all animated media',()=>{const {e,metadata,update}=fixture();metadata();update({},false);assert.equal(e.ambientBackdrop.hidden,true);assert.equal(e.relatedVideoMedia.children.length,0);});
test('manual ambient and next choice do not affect phone',()=>{const {e,metadata}=fixture();metadata();e.backgroundChoice.value='ambient';e.backgroundChoice.handlers.change();assert.equal(e.relatedVideoMedia.children.length,0);e.backgroundSkip.handlers.click();assert.equal(e.relatedVideoMedia.children.length,1);});
test('native is preferred while related choices remain selectable',()=>{const {b,e}=fixture();b.metadata({status:'ready',choices:[{provider:'bilibili',id:'BV1Fo4y1T7he',title:'test'}]});assert.equal(e.relatedVideoMedia.children.length,0);e.backgroundChoice.value='bilibili:BV1Fo4y1T7he';e.backgroundChoice.handlers.change();assert.equal(e.relatedVideoMedia.children.length,1);});
test('opening controls retains the background player',()=>{const {e,metadata,update}=fixture();metadata();const frame=e.relatedVideoMedia.children[0];update({externalBlocked:true});assert.equal(e.relatedVideoMedia.children[0],frame);assert.equal(e.relatedVideoSource.hidden,false);});
test('metadata correction resets previous choices',()=>{const {b,e,metadata,update}=fixture();metadata();update({metadataKey:'corrected'});assert.equal(b.choices.length,0);assert.equal(e.relatedVideoMedia.children.length,0);});
function youtubeFixture(){
 const f=fixture();const players=[];
 f.scope.YT=f.scope.window.YT={Player:function(mount,options){
  const p={options,time:0,state:1,seeks:[],muted:false,volume:100,plays:0,destroyed:false,
   mute(){this.muted=true;},setVolume(v){this.volume=v;},playVideo(){this.plays++;},destroy(){this.destroyed=true;},
   getPlayerState(){return this.state;},getCurrentTime(){return this.time;},seekTo(t){this.time=t;this.seeks.push(t);}};
  players.push(p);return p;
 }};
 f.b.metadata({status:'background',choices:[{provider:'youtube',id:'abcdefghijk',title:'test'}]});
 return {...f,players};
}
test('YouTube readiness seeks to the latest phone position after loading',()=>{
 const {advance,update,players}=youtubeFixture();const p=players[0];
 advance(6000);update({positionMs:16000});p.options.events.onReady({target:p});
 assert.equal(p.seeks[0],16);assert.equal(p.muted,true);assert.equal(p.volume,0);assert.equal(p.plays,1);
});
test('YouTube periodically corrects drift but throttles seeks and waits for buffering',()=>{
 const {b,advance,players}=youtubeFixture();const p=players[0];p.options.events.onReady({target:p});
 advance(3000);p.time=1;b.syncYouTube(p);assert.equal(p.seeks.length,2);
 p.time=1;b.syncYouTube(p);assert.equal(p.seeks.length,2);
 advance(3000);p.state=3;b.syncYouTube(p);assert.equal(p.seeks.length,2);
 p.state=1;b.syncYouTube(p);assert.equal(p.seeks.length,3);
});
test('late YouTube ready cannot restart a paused song',()=>{
 const {update,players}=youtubeFixture();const p=players[0];update({state:'PAUSED'});
 p.options.events.onReady({target:p});assert.equal(p.plays,0);assert.equal(p.destroyed,true);
});

test('automatic external choice stays pinned when native status changes',()=>{
 const {b,e,metadata,update}=fixture();metadata();const frame=e.relatedVideoMedia.children[0];
 b.native=true;update();assert.equal(e.relatedVideoMedia.children[0],frame);assert.equal(b.selection,'bilibili:BV1Fo4y1T7he');
});
test('native retry and an ended played video do not select another source',()=>{
 const {b,c,e}=fixture();b.metadata({status:'ready',choices:[{provider:'bilibili',id:'BV1Fo4y1T7he',title:'test'}]});
 b.update(c,true,false,'retrying');assert.equal(e.relatedVideoMedia.children.length,0);
 b.update(c,true,true,'playing');b.update(c,true,false,'error');assert.equal(e.relatedVideoMedia.children.length,0);
 b.update(c,true,true,'ended');assert.equal(e.relatedVideoMedia.children.length,0);
});
test('YouTube ending or mid-play failure keeps the same source',()=>{
 const {b,e,players}=youtubeFixture();const p=players[0];p.options.events.onReady({target:p});
 p.options.events.onStateChange({target:p,data:1});const selection=b.selection;
 p.options.events.onStateChange({target:p,data:0});assert.equal(b.selection,selection);assert.equal(b.ended,true);assert.equal(e.relatedVideoPanel.hidden,false);
 p.options.events.onError({target:p});assert.equal(b.selection,selection);assert.equal(b.failed,true);
});
test('brief progress outage keeps the identical embedded frame',()=>{
 const {ContextContinuity}=require('../ktv_sync/static/mv-player.js');const f=fixture();f.metadata();
 const guard=new ContextContinuity({now:f.scope.performance.now});guard.update(f.c);const frame=f.e.relatedVideoMedia.children[0];
 f.advance(1000);f.b.update(guard.update({...f.c,fresh:false,connected:false,recoverable:true}),true,false,'waiting');
 assert.equal(f.e.relatedVideoMedia.children[0],frame);
 f.advance(4000);f.b.update(guard.update({...f.c,fresh:false,connected:false}),true,false,'waiting');assert.equal(f.e.relatedVideoMedia.children.length,0);
});

const shared=(selection='bilibili:BV1Fo4y1T7he',revision=1)=>({binding:'song-binding',revision,selection,choices:[{provider:'bilibili',id:'BV1Fo4y1T7he',title:'shared'}]});
test('scenery YouTube uses looping clock and shared late viewer keeps the label',()=>{
 const f=youtubeFixture();const scenic={binding:'scene',revision:2,selection:'youtube:abcdefghijk',choices:[{provider:'youtube',id:'abcdefghijk',title:'Ocean scenery',match:'scenery',sceneLabel:'海边'}]};
 f.b.remove();f.b.update(f.c,true,false,'off',scenic);const p=f.players.at(-1);p.getDuration=()=>6;
 assert.equal(p.options.playerVars.start,0);assert.equal(p.options.playerVars.loop,1);assert.equal(p.options.playerVars.playlist,'abcdefghijk');
 p.options.events.onReady({target:p});assert.equal(p.seeks.at(-1),4);assert.equal(p.muted,true);
 p.options.events.onStateChange({target:p,data:0});assert.equal(f.b.ended,false);assert.equal(p.plays,2);
 assert.match(f.e.backgroundStatus.textContent,/歌词意象空镜.*海边/);
 const newcomer=youtubeFixture();newcomer.b.remove();newcomer.b.update(newcomer.c,true,false,'off',scenic);
 assert.equal(newcomer.b.scenic,true);
});
test('scenery Bili starts at zero instead of seeking beyond a short clip',()=>{
 const f=fixture(),scene=shared();scene.choices[0].match='scenery';scene.choices[0].sceneLabel='海边';
 f.b.update({...f.c,positionMs:300000},true,false,'off',scene);
 assert.equal(new URL(f.e.relatedVideoMedia.children[0].src).searchParams.get('t'),'0');
});
test('late viewer uses shared choice without a local metadata lookup',()=>{
 const f=fixture();f.b.update(f.c,true,false,'off',shared());
 assert.equal(f.b.selection,shared().selection);assert.equal(f.e.relatedVideoMedia.children.length,1);
 assert.equal(f.e.backgroundChoice.value,shared().selection);
 const frame=f.e.relatedVideoMedia.children[0];f.b.update(f.c,true,false,'off',shared());assert.equal(f.e.relatedVideoMedia.children[0],frame);
});
test('shared choice switches both clients; local video off stays off',()=>{
 const a=fixture(),b=fixture();
 for(const f of [a,b])f.b.update(f.c,true,false,'off',shared());
 for(const f of [a,b]){f.b.update(f.c,true,false,'off',shared('ambient',2));assert.equal(f.e.relatedVideoPanel.hidden,true);assert.equal(f.b.selection,'ambient');}
 b.b.update(b.c,false,false,'off',shared());assert.equal(b.e.relatedVideoMedia.children.length,0);assert.equal(b.b.selection,shared().selection);
 b.b.update(b.c,true,false,'off',shared());assert.equal(b.e.relatedVideoMedia.children.length,1);
});
test('shared video failure does not silently pick a different source',()=>{
 const f=fixture();f.b.update(f.c,true,false,'off',shared());const frame=f.e.relatedVideoMedia.children[0];frame.onerror();
 assert.equal(f.b.selection,shared().selection);assert.equal(f.b.failed,true);assert.equal(f.e.relatedVideoMedia.children[0],frame);
});
test('manual selection waits for server and does not echo shared updates',async()=>{
 const f=fixture();f.b.update(f.c,true,false,'off',shared());let calls=0,complete;
 f.b.onSelect=(selection,binding)=>{calls++;assert.equal(selection,'ambient');assert.equal(binding,'song-binding');return new Promise(resolve=>{complete=resolve;});};
 const pending=f.b.choose('ambient');assert.equal(f.b.selection,shared().selection);assert.equal(f.e.backgroundChoice.disabled,true);
 f.b.update(f.c,true,false,'off',shared('ambient',2));complete();await pending;
 assert.equal(f.b.selection,'ambient');assert.equal(calls,1);assert.equal(f.e.backgroundChoice.disabled,false);
});
test('failed selection keeps confirmed choice and reports failure',async()=>{
 const f=fixture();f.b.update(f.c,true,false,'off',shared());f.b.onSelect=async()=>{throw new Error('network unavailable');};
 await f.b.choose('ambient');assert.equal(f.b.selection,shared().selection);assert.equal(f.e.backgroundStatus.textContent,'network unavailable');
});
test('song change discards shared background and resets auto',()=>{
 const f=fixture();f.b.update(f.c,true,false,'off',shared());
 f.b.update({...f.c,trackGeneration:2,trackKey:'next'},true,false,'off',{binding:'next',revision:2,selection:'auto',choices:[]});
 assert.equal(f.b.selection,'auto');assert.equal(f.b.choices.length,0);assert.equal(f.e.relatedVideoMedia.children.length,0);
});

module.exports=async()=>{for(const [name,fn]of tests){try{await fn();}catch(e){e.message=name+': '+e.message;throw e;}}return {count:tests.length};};
if(require.main===module)module.exports().then(console.log).catch(e=>{console.error(e);process.exitCode=1;});
