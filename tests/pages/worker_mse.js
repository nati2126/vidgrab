// Dedicated-worker player for worker_mse.html.
const long = new URLSearchParams(location.search).has('long');
const ms = new MediaSource();
postMessage({ handle: ms.handle }, [ms.handle]);
let now = 0;
onmessage = (e) => { now = e.data.t; };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const append = (sb, data) => new Promise((done) => {
  sb.addEventListener('updateend', done, { once: true });
  sb.appendBuffer(data);
});
const ahead = (sb) => (sb.buffered.length ? sb.buffered.end(sb.buffered.length - 1) - now : 0);

ms.addEventListener('sourceopen', async () => {
  if (!long) {
    const sb = ms.addSourceBuffer('video/webm; codecs="vp9"');
    await append(sb, await (await fetch('/media.bin')).arrayBuffer());
    ms.endOfStream();
    return;
  }
  ms.duration = 60;
  const HEADER = 128;  // the pieces are disguised as JPEGs, like segments.html
  const get = async (url) => { const r = await fetch(url); return r.ok ? (await r.arrayBuffer()).slice(HEADER) : null; };
  const feed = async (sb, track) => {
    await append(sb, await get(`/disguised/${track}/init.jpg`));
    for (let n = 0; ; n++) {
      while (ahead(sb) > 8) await sleep(100);
      const piece = await get(`/disguised/${track}/${n}.jpg`);
      if (!piece) return;
      await append(sb, piece);
    }
  };
  const video = ms.addSourceBuffer('video/mp4; codecs="avc1.42E01E"');
  const audio = ms.addSourceBuffer('audio/mp4; codecs="mp4a.40.2"');
  await Promise.all([feed(video, 'v/240p'), feed(audio, 'a')]);
  ms.endOfStream();
});
