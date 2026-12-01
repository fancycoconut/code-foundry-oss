(()=>{
const $=(s,r=document)=>r.querySelector(s),$$=(s,r=document)=>[...r.querySelectorAll(s)];
const table=$('#runs');if(!table)return;
const body=table.tBodies[0],q=$('#q'),repo=$('#repo'),count=$('#count');
const store={get(k){try{return localStorage.getItem('foundry.'+k)}catch(e){return null}},
             set(k,v){try{localStorage.setItem('foundry.'+k,v)}catch(e){}}};
let status=$('.tile[data-status]')?(store.get('status')||'all'):'all';
const pairs=()=>$$('tr.run',body).map(r=>[r,r.nextElementSibling]);
function apply(){
  const text=q.value.trim().toLowerCase(),rp=repo.value;let shown=0;
  for(const [r,d] of pairs()){
    const ok=(status==='all'||r.dataset.status===status||(r.dataset.flags||'').split(' ').includes(status))&&(!rp||r.dataset.repo===rp)&&
             (!text||r.dataset.search.includes(text));
    r.hidden=!ok;d.hidden=!ok||!r.classList.contains('open');if(ok)shown++;
  }
  count.textContent=shown+' of '+pairs().length+' runs';
  $$('.tile[data-status]').forEach(t=>t.setAttribute('aria-pressed',t.dataset.status===status));
  store.set('status',status);
}
function toggle(r,open){
  open=open??!r.classList.contains('open');r.classList.toggle('open',open);
  r.nextElementSibling.hidden=!open;$('.toggle',r).setAttribute('aria-expanded',open);
}
body.addEventListener('click',e=>{
  if(e.target.closest('.copy'))return;
  if(e.target.closest('a,tr.detail'))return;
  const r=e.target.closest('tr.run');if(r)toggle(r);
});
$$('th[data-key] button').forEach(b=>b.addEventListener('click',()=>{
  const th=b.parentElement,key=th.dataset.key,dir=th.getAttribute('aria-sort')==='ascending'?-1:1;
  $$('th[data-key]').forEach(h=>h.removeAttribute('aria-sort'));
  th.setAttribute('aria-sort',dir>0?'ascending':'descending');
  const num=th.dataset.num!==undefined;
  pairs().sort(([a],[b])=>{let x=a.dataset[key]||'',y=b.dataset[key]||'';
    return (num?(+x)-(+y):x.localeCompare(y))*dir}).forEach(([r,d])=>body.append(r,d));
}));
$$('.tile[data-status]').forEach(t=>t.addEventListener('click',()=>{
  status=(status===t.dataset.status&&status!=='all')?'all':t.dataset.status;apply()}));
q.addEventListener('input',apply);repo.addEventListener('change',apply);
document.addEventListener('keydown',e=>{
  if(e.key==='/'&&document.activeElement.tagName!=='INPUT'&&document.activeElement.tagName!=='TEXTAREA'){e.preventDefault();q.focus()}
  if(e.key==='Escape'&&document.activeElement===q){q.value='';apply();q.blur()}
});
apply();
})();
