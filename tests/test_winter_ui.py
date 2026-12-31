"""Smoke-test both Mini App entry points and the animation lifecycle."""
from pathlib import Path
import shutil
import subprocess
import unittest


STATIC = Path(__file__).resolve().parents[1] / "miniapp_static"


class WinterUITests(unittest.TestCase):
    def test_both_entry_points_load_same_animation(self):
        for name in ("index.html", "index-economy-v2.html"):
            page = (STATIC / name).read_text(encoding="utf-8")
            self.assertIn('/winter.css?', page)
            self.assertLess(page.index('/winter.js?'), page.index('/app.js?'))

    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_kitten_replay_and_reduced_motion(self):
        script = """
        const assert = require('node:assert/strict');
        const document = {addEventListener() {}};
        const frames = [];
        const requestAnimationFrame = fn => frames.push(fn);
        let reduced = false;
        const matchMedia = () => ({matches: reduced});
        const ctx = new Proxy({}, {get: () => () => {}});
        const layer = {dataset:{}, isConnected:true, getContext:()=>ctx};
        peekKitten(layer);
        peekKitten(layer);
        assert.equal(frames.length, 1);
        frames.shift()(performance.now()+1200);
        frames.shift()(performance.now()+4000);
        assert.equal(layer.dataset.playing, undefined);
        assert.equal(frames.length, 0);
        reduced = true;
        let cleanup;
        const setTimeout = fn => {cleanup=fn};
        peekKitten(layer);
        assert.equal(frames.length, 0);
        cleanup();
        assert.equal(layer.dataset.playing, undefined);
        """
        source = (STATIC / "winter.js").read_text(encoding="utf-8")
        subprocess.run(["node", "-"], input=script + "\n" + source,
                       text=True, check=True, timeout=10)
