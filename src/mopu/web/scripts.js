'use strict';
(() => {
  const dialog = $('scriptsDialog');
  let recording = false, checking = false, picking = false, busy = false;
  let rows = [], packageName = '', generation, confirmed = 0;

  const request = (operation, args = {}) => api('script', {operation, generation, ...args});
  const message = text => { $('scriptMessage').textContent = text; };
  function render() {
    $('scriptTeach').hidden = !recording;
    $('scriptLibrary').hidden = recording;
    $('scriptKeyword').disabled = recording;
    for (const id of ['scriptInput','scriptTap','scriptBack']) $(id).hidden = checking;
    $('scriptCheck').hidden = !checking;
    $('scriptSave').disabled = checking || !confirmed;
    $('scriptRun').disabled = !$('scriptSaved').value;
  }
  async function library() {
    const data = await request('list');
    $('scriptSaved').replaceChildren(...data.scripts.map(s => new Option(s.name, s.id)));
    render();
  }
  async function controls() {
    const data = await request('observe');
    rows = data.controls;
    packageName = data.package;
    $('scriptControl').replaceChildren(...rows.map((row, i) => {
      const target = row.target;
      return new Option([row.text || target.label, target.id || target.type].filter(Boolean).join(' · '), i);
    }));
  }
  function bind(id, action) {
    $(id).onclick = async () => {
      if (busy) return;
      busy = true;
      try { await action(); }
      catch (e) { message(e.message); }
      finally { busy = false; render(); }
    };
  }
  bind('scriptsOpen', async () => {
    const current = state?.generation;
    if (current !== generation) { recording = checking = picking = false; confirmed = 0; }
    generation = current;
    dialog.showModal();
    const status = await request('status');
    recording = status.recording; checking = status.pending; confirmed = status.confirmed;
    if (status.failed) message('上一次操作未确认，请检查现场并放弃本段录制。');
    if (recording) await controls(); else await library();
  });
  bind('scriptBegin', async () => {
    await request('begin', {name:$('scriptName').value, keyword:$('scriptKeyword').value});
    recording = true; checking = false; confirmed = 0;
    message('选取本次导航要操作的控件。');
    await controls();
  });
  bind('scriptRefresh', controls);
  for (const [id, kind] of [['scriptTap','tap'],['scriptInput','input'],['scriptBack','back']]) {
    bind(id, async () => {
      const row = rows[$('scriptControl').value];
      if (!row) throw Error('请先选取控件');
      await request('step', {package:packageName, action_kind:kind, target:row.target});
      checking = true;
      message('选取点完后应该出现的控件或搜索结果。');
      await controls();
    });
  }
  bind('scriptCheck', async () => {
    const row = rows[$('scriptControl').value];
    if (!row) throw Error('请选取核对结果');
    const check = {...row.target};
    if (row.text) check.text = row.text;
    const result = await request('confirm', {check});
    checking = false; confirmed = result.confirmed;
    message('已核对 '+confirmed+' 步，可继续录制或保存。');
  });
  bind('scriptSave', async () => {
    const saved = await request('save');
    recording = false; message('已保存 '+saved.name); await library();
    $('scriptSaved').value = saved.id;
  });
  bind('scriptCancel', async () => {
    await request('cancel'); recording = checking = false; message('录制已结束。'); await library();
  });
  bind('scriptRun', async () => {
    message('正在运行…');
    $('scriptStop').hidden = false;
    let result;
    try { result = await request('run', {id:$('scriptSaved').value, keyword:$('scriptKeyword').value}); }
    finally { $('scriptStop').hidden = true; }
    message(result.verified ? '已核对 '+result.completed+' 步：'+JSON.stringify(result.matched)
      : '第 '+result.stopped_at+' 步停止：'+result.reason);
  });
  $('scriptStop').onclick = async () => {
    try { await request('stop'); message('已请求停止，正在核对最后一步。'); } catch(e) { message(e.message); }
  };
  bind('scriptPick', async () => {
    await controls();
    picking = true; dialog.close(); toast('点击投屏选取控件');
  });
  canvas.addEventListener('pointerdown', async e => {
    if (!picking) return;
    e.preventDefault(); e.stopImmediatePropagation(); picking = false;
    dialog.showModal();
    try {
      const rect = canvas.getBoundingClientRect();
      const point = {fx:(e.clientX-rect.left)/rect.width, fy:(e.clientY-rect.top)/rect.height};
      const result = await request('pick', point);
      await controls();
      const index = rows.findIndex(row => JSON.stringify(row.target) === JSON.stringify(result.target));
      if (index < 0) throw Error('页面发生变化，请重选');
      $('scriptControl').value = String(index);
      if (!checking) $('scriptTap').click();
      else message('请核对所选控件，然后确认结果。');
    } catch (err) { message(err.message); }
  }, true);
})();
