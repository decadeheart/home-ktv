/* Full-page muted embeds follow the phone; lyrics and controls stay above them. */
(() => {
  'use strict';
  const keyOf = c => JSON.stringify([c?.serverSessionId,c?.trackGeneration,c?.trackKey,c?.metadataKey]);
  class Backdrops {
    constructor(onPreference, onSelect) {
      this.onSelect=onSelect;this.shared=null;this.sharedStamp='';this.pending=false;this.sharedError='';
      this.onPreference=onPreference; this.choices=[]; this.identity=''; this.selection='auto';
      this.native=false; this.nativePlayed=false; this.nativeStatus=''; this.frameKey=''; this.epoch=0;
      this.ambient=document.getElementById('ambientBackdrop');
      this.panel=document.getElementById('relatedVideoPanel');
      this.media=document.getElementById('relatedVideoMedia');
      this.select=document.getElementById('backgroundChoice');
      this.label=document.getElementById('backgroundStatus');
      this.select.addEventListener('change',()=>this.choose(this.select.value));
      document.getElementById('backgroundSkip').addEventListener('click',()=>{
        const next=this.choices.findIndex(c=>c.provider+':'+c.id===this.activeChoice)+1;
        this.choose(next<this.choices.length?this.choices[next].provider+':'+this.choices[next].id:'ambient');
      });
    }
    async choose(value){
      if(!this.onSelect){this.selection=value;if(value==='auto'){this.native=true;this.nativePlayed=false;}this.onPreference();this.render();return;}
      if(this.pending)return;
      const binding=this.shared?.binding;
      this.pending=true;this.sharedError='';this.select.disabled=true;document.getElementById('backgroundSkip').disabled=true;
      this.label.textContent='正在同步到所有设备…';
      try{await this.onSelect(value,binding);}
      catch(error){if(binding===this.shared?.binding)this.sharedError=error.message||'背景同步失败，请重试';}
      finally{this.pending=false;this.select.disabled=false;document.getElementById('backgroundSkip').disabled=false;this.select.value=this.selection;this.render();}
    }
    options(){
      this.select.replaceChildren(...[['auto','自动选择'],['ambient','动态氛围背景'],...this.choices.map(c=>[c.provider+':'+c.id,(c.match==='scenery'?'空镜 · '+(c.sceneLabel||'自然风景')+' · ':'')+(c.provider==='bilibili'?'B站':'YouTube')+' · '+c.title])].map(([value,text])=>{const o=document.createElement('option');o.value=value;o.textContent=text;return o;}));
      this.select.value=this.selection;
    }
    applyShared(shared){
      if(!shared)return;
      this.shared=shared;
      const choices=new Map(this.choices.map(c=>[c.provider+':'+c.id,c]));
      for(const c of shared.choices||[])choices.set(c.provider+':'+c.id,c);
      const combined=[...choices.values()];
      if(JSON.stringify(combined)!==JSON.stringify(this.choices)){this.choices=combined;this.options();}
      const stamp=shared.binding+':'+shared.revision;
      if(stamp===this.sharedStamp)return;
      this.sharedStamp=stamp;this.sharedError='';this.selection=shared.selection;this.select.value=this.selection;
      if(this.selection==='auto'){this.native=true;this.nativePlayed=false;}
      this.onPreference();
    }
    get overrideNative(){return this.selection!=='auto';}
    phoneSeconds(){
      const c=this.context;
      const elapsed=c?.state==='PLAYING'?Math.min(1500,Math.max(0,performance.now()-this.updatedAt))*(c.speed||1):0;
      return Math.max(0,((c?.positionMs||0)+elapsed)/1000);
    }
    syncYouTube(player,force=false){
      player.mute();player.setVolume(0);
      const now=performance.now(), duration=player.getDuration?.()||0;
      const target=this.scenic?(duration>0?this.phoneSeconds()%duration:0):this.phoneSeconds();
      if(force || player.getPlayerState()===1 && Math.abs(player.getCurrentTime()-target)>1.2 && now-(this.ytSeekAt??-Infinity)>2500){
        this.ytSeekAt=now;player.seekTo(target,true);
      }
      const speed=this.scenic?1:this.context?.speed||1;
      if(player.getAvailablePlaybackRates?.().includes(speed) && player.getPlaybackRate()!==speed)player.setPlaybackRate(speed);
    }
    metadata(result){this.native=result.status==='ready';this.choices=Array.isArray(result.choices)?result.choices:[];
      this.options();this.applyShared(this.shared);this.render();}
    update(c,enabled,nativeShowing,status,shared){
      const identity=keyOf(c), now=performance.now();
      if(identity!==this.identity){this.identity=identity;this.shared=null;this.sharedStamp='';this.sharedError='';this.native=false;this.nativePlayed=false;this.choices=[];this.selection='auto';this.remove();
        this.select.replaceChildren(...[['auto','自动选择'],['ambient','动态氛围背景']].map(([value,text])=>{const o=document.createElement('option');o.value=value;o.textContent=text;return o;}));}
      const sought=this.context&&Math.abs(c.positionMs-this.context.positionMs-(this.context.state==='PLAYING'?(now-this.updatedAt)*(this.context.speed||1):0))>2000;
      this.context={...c};this.updatedAt=now;this.enabled=enabled;this.nativeShowing=nativeShowing;this.nativeStatus=status;
      this.applyShared(shared);
      if(nativeShowing&&this.native)this.nativePlayed=true;
      if(sought)this.remove();this.render();
    }
    remove(){this.epoch++;clearTimeout(this.timer);clearInterval(this.muteTimer);this.timer=null;this.ytSeekAt=-Infinity;this.started=false;this.ended=false;this.failed=false;try{this.yt?.destroy();}catch(_){}this.yt=null;this.media.replaceChildren();this.frameKey='';this.panel.hidden=true;document.getElementById('relatedVideoSource').hidden=true;document.body.classList.remove('has-related-video');}
    render(){
      const c=this.context;
      const running=!!(this.enabled&&c?.trackKey&&c.visible&&c.connected&&c.fresh&&c.state==='PLAYING');
      this.ambient.hidden=!running||this.nativeShowing&&this.selection==='auto';
      if(!running){if(this.frameKey)this.remove();return;}
      let chosen=this.selection==='auto'?((!this.native||!this.nativePlayed&&this.nativeStatus==='error')?this.choices[0]:null):this.choices.find(x=>x.provider+':'+x.id===this.selection);
      if(this.selection==='ambient')chosen=null;
      this.label.textContent=chosen?(this.ended?'视频已结束，保留当前画面；可手动换背景。':this.failed?'当前视频播放中断，可手动换背景。':c.recovering?'播放进度短暂延迟，保持当前视频，恢复后自动校准。':'相关视频由第三方播放器加载；打不开时可换一个背景。'):this.nativeShowing&&this.selection==='auto'?'正在显示匹配 MV。':'正在显示动态氛围背景，声音仍由手机播放。';
      if(chosen?.match==='scenery'&&!this.failed&&!this.ended)this.label.textContent='歌词意象空镜 · '+(chosen.sceneLabel||'自然风景')+'，不是原曲 MV。';
      if(this.pending)this.label.textContent='正在同步到所有设备…';
      else if(this.sharedError)this.label.textContent=this.sharedError;
      else if(this.shared?.selection!=='auto'&&this.shared)this.label.textContent='大家共用这个背景。'+this.label.textContent;
      if(!chosen){if(this.frameKey)this.remove();return;}
      const id=chosen.provider+':'+chosen.id;
      if(this.selection==='auto'){this.selection=id;this.select.value=id;this.onPreference();}
      if(id===this.frameKey)return;
      this.remove();this.frameKey=id;this.activeChoice=id;this.scenic=chosen.match==='scenery';
      this.panel.hidden=false;document.body.classList.add('has-related-video');
      const link=document.getElementById('relatedVideoSource');link.hidden=false;link.textContent=(chosen.provider==='bilibili'?'B站':'YouTube')+' · 相关视频';link.href=chosen.provider==='bilibili'?'https://www.bilibili.com/video/'+encodeURIComponent(chosen.id):'https://www.youtube.com/watch?v='+encodeURIComponent(chosen.id);
      const epoch=this.epoch, start=this.scenic?0:Math.max(0,Math.floor((c.positionMs||0)/1000));
      const failure=()=>{if(epoch!==this.epoch)return;if(this.started||this.shared?.selection===id){this.failed=true;clearTimeout(this.timer);clearInterval(this.muteTimer);this.yt?.pauseVideo?.();this.render();return;}const next=this.choices[this.choices.findIndex(x=>x.provider+':'+x.id===id)+1];this.selection=next?next.provider+':'+next.id:'ambient';this.select.value=this.selection;this.onPreference();this.remove();this.render();};
      if(chosen.provider==='bilibili'&&/^BV[A-Za-z0-9]{10}$/.test(chosen.id)){
        const frame=document.createElement('iframe');frame.tabIndex=-1;frame.title='B站相关音乐视频（静音）';frame.allow='autoplay; fullscreen';frame.referrerPolicy='strict-origin-when-cross-origin';
        frame.src='https://player.bilibili.com/player.html?'+new URLSearchParams({bvid:chosen.id,autoplay:'1',muted:'1',danmaku:'0',t:String(start)});
        frame.onerror=failure;frame.onload=()=>{if(epoch===this.epoch){this.started=true;clearTimeout(this.timer);}};this.timer=setTimeout(failure,15000);this.media.append(frame);
      }else if(chosen.provider==='youtube'&&/^[A-Za-z0-9_-]{11}$/.test(chosen.id)){
        const mount=document.createElement('div');this.media.append(mount);this.timer=setTimeout(failure,15000);
        const startPlayer=()=>{if(epoch!==this.epoch)return;this.yt=new YT.Player(mount,{videoId:chosen.id,playerVars:{autoplay:0,controls:0,playsinline:1,start:this.scenic?0:Math.floor(this.phoneSeconds()),...(this.scenic?{loop:1,playlist:chosen.id}:{}),origin:location.origin},events:{onReady:e=>{if(epoch!==this.epoch){e.target.destroy();return;}clearTimeout(this.timer);e.target.getIframe?.().setAttribute('tabindex','-1');this.syncYouTube(e.target,true);e.target.playVideo();this.muteTimer=setInterval(()=>{if(epoch===this.epoch&&!this.ended&&!this.failed)this.syncYouTube(e.target);},500);},onStateChange:e=>{if(epoch!==this.epoch)return;e.target.mute();if(e.data===1){this.started=true;this.syncYouTube(e.target);}if(e.data===0){if(this.scenic){this.syncYouTube(e.target,true);e.target.playVideo();}else{this.ended=true;this.render();}}},onError:failure}});};
        if(window.YT?.Player)startPlayer();else{window.onYouTubeIframeAPIReady=startPlayer;if(!document.getElementById('youtubeApiScript')){const s=document.createElement('script');s.id='youtubeApiScript';s.src='https://www.youtube.com/iframe_api';s.onerror=failure;document.head.append(s);}}
      }else failure();
    }
  }
  window.KTVBackdrops=Backdrops;
})();
