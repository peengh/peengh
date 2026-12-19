(() => {
  const key = 'peengh.saved.v1';
  const dialog = document.querySelector('#watch');
  const status = document.querySelector('#watch-status');
  const list = document.querySelector('#watch-list');
  const saves = document.querySelectorAll('.watch-save');
  const opens = document.querySelectorAll('.watch-open');
  const money = n => 'Rs ' + n.toLocaleString('en-US');
  const read = () => {
    try {
      const rows = JSON.parse(localStorage.getItem(key) || '[]');
      return rows.filter(r => r && Number.isSafeInteger(r.id) && ['approved','non_pta'].includes(r.pta)).slice(0,20);
    } catch { return []; }
  };
  const same = (a,b) => a.id === b.id && a.pta === b.pta;
  const phone = b => ({id:Number(b.dataset.phone),pta:b.dataset.pta,name:b.dataset.name});
  function refresh() {
    const rows = read();
    opens.forEach(b => {
      b.hidden = false;
      b.querySelector('span').textContent = rows.length ? '(' + rows.length + ')' : '';
    });
    saves.forEach(b => {
      b.hidden = false;
      const saved = rows.some(r => same(r,phone(b)));
      b.setAttribute('aria-pressed',String(saved));
      b.setAttribute('aria-label',(saved?'Remove ':'Save ') + b.dataset.name);
      b.querySelector('span').textContent = saved ? 'Saved' : 'Save';
    });
  }
  function write(rows) {
    try {
      localStorage.setItem(key,JSON.stringify(rows));
      refresh();
      return true;
    } catch {
      if (!dialog.open) dialog.showModal();
      status.textContent = 'Saving is unavailable. Allow site storage in your browser.';
      return false;
    }
  }
  function element(parent,tag,text,cls) {
    const node = document.createElement(tag);
    node.textContent = text;
    if (cls) node.className = cls;
    parent.append(node);
    return node;
  }
  let generation = 0;
  async function show() {
    const ticket = ++generation;
    const rows = read();
    if (!dialog.open) dialog.showModal();
    list.replaceChildren();
    status.textContent = rows.length ? 'Checking offers…' : 'Choose Save on a phone to track it here.';
    if (!rows.length) return;
    const params = new URLSearchParams({evidence:'1'});
    rows.forEach(r => params.append('id',r.id));
    let prices = [];
    try {
      const response = await fetch('/api/saved-phones?' + params,{cache:'no-store'});
      if (!response.ok) throw new Error();
      prices = await response.json();
      if (ticket !== generation) return;
      status.textContent = '';
    } catch {
      if (ticket !== generation) return;
      status.textContent = 'Could not check prices. Reopen your list to retry.';
    }
    for (const row of rows) {
      const current = prices.find(p => same(row,{id:p.id,pta:p.pta_status}));
      const block = element(list,'article','');
      const link = element(block,current?'a':'b',current?.title || row.name,'home-gap-title');
      if (current) {
        link.href = '/mobiles/' + encodeURIComponent(current.slug) + '?pta=' + row.pta;
        const compare = element(block,'a','Compare phones →','trend-link');
        compare.href = '/compare?first=' + encodeURIComponent(current.slug) + '&pta=' + row.pta;
      }
      element(block,'p',(row.pta==='approved'?'PTA approved':'Non-PTA') + ' · ' +
        (current ? (current.exact_variant ? '' : 'From ') + money(current.price) : 'Price unavailable'));
      if (current && current.exact_variant && row.target && current.price<=row.target)
        element(block,'strong','Target reached','home-price');
      const form = element(block,'form','','budget-row');
      const label = element(form,'label','Target price in Rs ');
      const input = element(label,'input','','home-ghost');
      input.type='number'; input.min='1'; input.max='99999999'; input.placeholder='Optional';
      input.value=row.target || '';
      element(form,'button','Update','home-buy').type='submit';
      const remove = element(form,'button','Remove','home-ghost');
      remove.type='button';
      remove.onclick = () => { if (write(read().filter(r => !same(r,row)))) show(); };
      form.onsubmit = async event => {
        event.preventDefault();
        if (write(read().map(r => same(r,row)?{...r,target:Number(input.value)}:r))) {
          await show();
          if (!status.textContent) status.textContent = input.value ? 'Target saved.' : 'Target cleared.';
        }
      };
    }
  }
  saves.forEach(b => b.onclick = () => {
    const rows = read(), next = phone(b);
    if (rows.some(r => same(r,next))) write(rows.filter(r => !same(r,next)));
    else if (rows.length<20) { if (write([next,...rows])) show(); }
    else show().then(() => { status.textContent='Remove a phone to save another. This list holds 20.'; });
  });
  opens.forEach(b => b.onclick = show);
  window.addEventListener('storage',e => { if (e.key===key) { refresh(); if(dialog.open) show(); } });
  window.addEventListener('pageshow',refresh);
  refresh();
})();
