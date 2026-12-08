"""Game detection for the local model (it must stay off the GPU while a game runs)."""
import os
import tempfile
import unittest

from honyaku import localllm


class Windows(unittest.TestCase):
    def test_games_by_the_gaming_workspace_rules(self):
        clients = [
            {"class": "google-chrome", "workspace": {"name": "2"}, "contentType": "none", "tags": []},
            {"class": "steam_app_2221790", "workspace": {"name": "gaming"}, "contentType": "none", "tags": []},
        ]
        self.assertEqual(localllm.game_windows(clients), ["steam_app_2221790"])
        self.assertEqual(localllm.game_windows([{"class": "x", "workspace": {"name": "gaming"}}]), ["x"])
        self.assertEqual(localllm.game_windows([{"class": "x", "contentType": "game"}]), ["x"])
        self.assertEqual(localllm.game_windows([{"class": "gamescope"}]), ["gamescope"])
        self.assertEqual(localllm.game_windows([{"class": "steam", "workspace": {"name": "1"}}]), [])


class Processes(unittest.TestCase):
    def proc(self, cmdlines):
        d = tempfile.mkdtemp()
        for pid, cmd in enumerate(cmdlines, start=100):
            os.makedirs(f"{d}/{pid}")
            with open(f"{d}/{pid}/cmdline", "wb") as f:
                f.write(("\0".join(cmd) if isinstance(cmd, list) else cmd.replace(" ", "\0")).encode())
        return d

    def test_steam_launch_and_proton(self):
        d = self.proc(["/usr/bin/steam -silent", "/home/tester/.steam/ubuntu12_32/reaper SteamLaunch AppId=2221790 --",
                       "/usr/bin/discord"])
        self.assertEqual(localllm.game_processes(d), ["reaper"])
        d = self.proc(["/home/tester/proton/files/bin/wine64-preloader C:\\Game\\game.exe"])
        self.assertTrue(localllm.game_processes(d))
        d = self.proc([["Z:\\games\\AION2\\aion2.exe", "-fullscreen"]])
        self.assertEqual(localllm.game_processes(d), ["aion2.exe"])
        d = self.proc(["/usr/bin/python3 /home/tester/.steam/common/Proton/proton waitforexitandrun game.exe"])
        self.assertEqual(localllm.game_processes(d), ["python3"])

    def test_mentioning_games_is_not_a_game(self):
        d = self.proc([["/usr/bin/zsh", "-c", "exec -a 'reaper SteamLaunch AppId=1' sleep 9; grep proton x.exe"],
                       ["/usr/bin/nvim", "notes/proton-setup.md"], ["/usr/bin/protonvpn-app"]])
        self.assertEqual(localllm.game_processes(d), [])

    def test_ordinary_apps_and_extra_names(self):
        d = self.proc(["/usr/bin/steam -silent", "/opt/google/chrome/chrome --type=gpu-process", "/usr/bin/kitty"])
        self.assertEqual(localllm.game_processes(d), [])
        d = self.proc(["/opt/mygame/MyGame -fullscreen"])
        self.assertEqual(localllm.game_processes(d, extra=("MyGame",)), ["MyGame"])


if __name__ == "__main__":
    unittest.main()
