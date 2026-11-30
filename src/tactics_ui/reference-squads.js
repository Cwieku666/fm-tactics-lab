'use strict';
// Reference squads: invented squads from the Premier League down to the National League, loaded onto the current team.
let referenceSquadInfo = null, referenceSquadLoading = false;
const referenceSquadChoice = ['pl-middle', 'pl-middle'];

const referenceSquadsPlayersPrevious = playersView;
playersView = function(){
 const html = referenceSquadsPlayersPrevious();
 // A team bound to a career save keeps that save's players.
 if(team().roster_source || team().squad) return html;
 if(!referenceSquadInfo){
  if(!referenceSquadLoading){
   referenceSquadLoading = true;
   api('/api/reference-squads').then(info => {referenceSquadInfo = info}).catch(() => {referenceSquadInfo = {tiers: []}})
    .finally(() => {referenceSquadLoading = false; if(view === 'players') render()});
  }
  return html;
 }
 if(!referenceSquadInfo.tiers.length) return html;
 const options = referenceSquadInfo.tiers.map(t => ({id: t.id, label: t.label}));
 const controls = `<section class="team-bulk-controls" aria-label="参考阵容"><div><h3>${esc(team().name)} · 参考阵容</h3><p class="tiny muted">合成的参考球员不是真实球员</p></div><div class="team-bulk-actions"><label class="field"><span>选择水平</span>${select(options, referenceSquadChoice[side], 'id="reference-squad-tier"')}</label><button id="reference-squad-apply" class="button">载入参考阵容</button></div></section>`;
 return html.replace('<div class="player-summary">', () => controls + '<div class="player-summary">');
};

async function applyReferenceSquad(){
 const tier = $('#reference-squad-tier').value, button = $('#reference-squad-apply');
 try{
  button.disabled = true;
  const result = await api('/api/reference-squads/apply', {scenario: clone(state), side, tier});
  state = result.scenario; player = 0; referenceSquadChoice[side] = tier;
  save(); render(); toast(`${team().name}已载入参考阵容`);
 }catch(e){
  button.disabled = false;
  toast(e.message || '载入参考阵容失败');
 }
}

const referenceSquadsBindPrevious = bind;
bind = function(){
 referenceSquadsBindPrevious();
 if(view !== 'players') return;
 const apply = $('#reference-squad-apply');
 if(!apply) return;
 apply.onclick = applyReferenceSquad;
 $('#reference-squad-tier').onchange = e => {referenceSquadChoice[side] = e.target.value};
};
