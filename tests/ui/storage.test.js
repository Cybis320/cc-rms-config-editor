// Drive the Storage page in jsdom with a fixed server answer and check what it detects
// on its own: stacked stills, the other data on the disk, the raw video really written.
//
//   npm install jsdom@22            # once, anywhere on the path
//   node tests/ui/storage.test.js
//
// tests/ui/storage-state.json is /api/storage-sim for six stations sharing a 1,795 GB
// disk with the system and podsky. Their configs say frame_file_type jpg and
// frame_stack 8 (so the stills are 16-bit PNGs, measured by day only), declare 8 Mbps
// of raw video where 12 is on disk, and 196 GB of the disk is not RMS's.
const { JSDOM } = require('jsdom');
const fs = require('fs');
const path = require('path');

const stat = path.join(__dirname, '..', '..', 'config_editor', 'static');
const inputs = JSON.parse(fs.readFileSync(path.join(__dirname, 'storage-state.json'), 'utf8'));

function page(state) {
  const html = fs.readFileSync(path.join(stat, 'storage.html'), 'utf8')
    .replace('/*__SIM__*/null', JSON.stringify(state))
    .replace('<script src="/storage-sim.js"></script>', '<script>' + fs.readFileSync(path.join(stat, 'storage-sim.js'), 'utf8') + '</script>');
  const errors = [];
  const dom = new JSDOM(html, { runScripts: 'dangerously', pretendToBeVisual: true, url: 'http://localhost/storage',
    beforeParse(win) {
      win.fetch = async () => ({ ok: true, json: async () => state });
      win.addEventListener('error', (e) => errors.push(String((e.error && e.error.stack) || e.message)));
    } });
  const d = dom.window.document;
  return new Promise((done) => setTimeout(() => done({
    errors,
    value: (k) => { const e = d.querySelector(`.ctl[data-key=${k}]`); return e ? parseFloat(e.querySelector('input[type=number]').value) : null; },
    hint: (k) => { const e = d.querySelector(`.ctl[data-key=${k}] .hint`); return e ? e.textContent : ''; },
    findings: [...d.querySelectorAll('ul.find li')].map((e) => e.textContent),
    tiles: [...d.querySelectorAll('.tile')].map((e) => e.textContent),
    tune: () => d.querySelector('.grp.tune button.primary').click(),
    tuneSays: () => d.querySelector('.grp.tune').textContent,
    get tilesNow() { return [...d.querySelectorAll('.tile')].map((e) => e.textContent); },
    close: () => dom.window.close(),
  }), 800));
}

let failed = 0;
function check(name, ok, detail) {
  console.log((ok ? 'PASS ' : 'FAIL ') + name + (ok || detail == null ? '' : '\n     ' + detail));
  if (!ok) failed++;
}

(async () => {
  let p = await page(inputs);
  check('the page loads', !p.errors.length, p.errors.join('\n'));
  // 1920x1080 16-bit stacks: day 2.4 B/px measured, night estimated; a jpg would be ~0.2 MB
  check('frame_stack: stills are sized as 16-bit PNGs though frame_file_type says jpg', p.value('still_mb') > 2.5 && /16-bit PNG: day .* night .*\(estimate\)/.test(p.hint('still_mb')), `${p.value('still_mb')} · ${p.hint('still_mb')}`);
  check('... and frame_stack is shown, the unseen mode said', p.value('frame_stack') === 8 && p.findings.some((f) => /only partly measured/.test(f)));
  check('other data on the disk is the measured, with podsky\'s growth', p.value('other_gb') === 196 && /podsky 27\.0 GB, growing to ~75 GB/.test(p.hint('other_gb')), p.hint('other_gb'));
  check('the fullest point counts the other data', p.tiles.some((f) => /Disk at its fullest.*196 GB of it not RMS's/.test(f)), p.tiles.join(' | '));
  check('... and said in the findings', p.findings.some((f) => /196 GB of this disk is counted as not RMS's \(podsky/.test(f)));
  check('raw video above the declared bitrate is a problem', p.findings.some((f) => /runs at 12\.0 Mbps, above the 8\.0 declared/.test(f)), p.findings.join('\n     '));
  check('the settings that looked fine do not fit', p.findings.some((f) => /The disk fills during capture/.test(f)));
  p.close();

  // the same stations on stock RMS, alone on the disk: nothing above applies
  const plain = JSON.parse(JSON.stringify(inputs));
  plain.disks[0].other = null;
  for (const s of plain.disks[0].stations) { s.settings.frame_stack = 1; s.present.frame_stack = false; s.measured.stills = {}; s.measured.video_mbps = 8.0; }
  p = await page(plain);
  check('without frame_stack the configured type is used, and estimated until measured', !p.errors.length && p.value('still_mb') < 1 && /estimate — no jpg stills/.test(p.hint('still_mb')) && p.value('frame_stack') === null, p.hint('still_mb'));
  check('nothing measured: other data stays 0 and says so', p.value('other_gb') === 0 && /not measured yet/.test(p.hint('other_gb')));
  check('video at the declared rate: no finding', !p.findings.some((f) => /declared/.test(f)));
  p.close();

  // night stills measured too, on a station that only captures at night: the night size alone
  const night = JSON.parse(JSON.stringify(inputs));
  for (const s of night.disks[0].stations) { s.settings.continuous_capture = false; s.measured.stills.png16.modes.n = { bpp: 1.0, files: 500, at: 1 }; }
  p = await page(night);
  check('night-only capture uses the night stills', Math.abs(p.value('still_mb') - 1.98) < 0.02 && !p.findings.some((f) => /partly measured/.test(f)), String(p.value('still_mb')));
  p.close();

  // raw video on and no bitrate in the files: the video on disk says 8.4 Mbps
  const undeclared = JSON.parse(JSON.stringify(plain));
  for (const s of undeclared.disks[0].stations) { s.settings.raw_video_bitrate_mbps = null; s.present.raw_video_bitrate_mbps = false; s.measured.video_mbps = 8.4; }
  p = await page(undeclared);
  check('an undeclared bitrate is taken from the video on disk, rounded up', !p.errors.length && p.value('mbps') === 8.5 && /taken from the video on disk/.test(p.hint('mbps')), `${p.value('mbps')} · ${p.hint('mbps')}`);
  check('... simulated, and to be written', p.tiles.some((t) => /Raw video kept.*GB per station per day/.test(t)) && p.findings.some((f) => /not declared in the files: 8\.5 Mbps/.test(f)) && p.findings.some((f) => /raw_video_bitrate_mbps\s+unset → 8\.5/.test(f)), p.tiles[0] + ' | ' + p.findings.join(' | '));
  p.close();
  for (const s of undeclared.disks[0].stations) s.measured.video_mbps = null;
  p = await page(undeclared);
  check('no bitrate and no video on disk: said as a problem, not simulated as no video at all', p.value('mbps') === 0 && p.findings.some((f) => /NO raw video in this simulation/.test(f)), p.findings.join(' | '));
  p.tune();
  await new Promise((r) => setTimeout(r, 1500));
  check('... and the auto-tune refuses', /Cannot tune: raw_video_save is on but no bitrate is known/.test(p.tuneSays()), p.tuneSays());
  p.close();

  console.log(failed ? `${failed} FAILED` : 'all passed');
  process.exit(failed ? 1 : 0);
})();
