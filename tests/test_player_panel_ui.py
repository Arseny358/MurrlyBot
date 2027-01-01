"""Regression: opening admin from the scrolled profile hid player search."""
import shutil
import subprocess
import unittest
from pathlib import Path


STATIC = Path(__file__).resolve().parents[1] / "miniapp_static"


class PlayerPanelUiTests(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "Node.js unavailable")
    def test_scrolled_profile_to_player_search(self):
        script = """
        const assert = require('node:assert/strict');
        const assertVisible = async () => {
          state = {profile:{display_name:'Test'},wallet:{},admin_eligible:false};
          assert(!profileView().includes('open-progress'));
          state.admin_eligible = true;
          assert(profileView().includes('open-progress'));
          let offset = 455;
          window.scrollTo = (_,y) => offset = y;
          api = async () => ({settings:{},audit:[],stats:{}});
          adminSession = 'test';
          await openAdmin();
          assert.equal(offset,0);
          assert.match(appEl.innerHTML, /<section[^>]*id="player-panel"/);
          assert(appEl.innerHTML.includes('id="player-search"'));
          const html = appEl.innerHTML;
          render();
          assert.equal(appEl.innerHTML, html);
          await openAdmin(true);
          assert.equal(scrolled,'player-panel');
        };
        assertVisible().catch(e=>{console.error(e);process.exitCode=1;});
        """
        mocks = """
        let scrolled;
        const window={}, sessionStorage={getItem(){}};
        const document={querySelectorAll:()=>[],getElementById:id=>({
          addEventListener(){},scrollIntoView(){scrolled=id}
        })};
        """
        source = (STATIC / "app.js").read_text(encoding="utf-8").rsplit("boot();", 1)[0]
        subprocess.run(["node"], input=mocks + source + script, text=True, check=True)
