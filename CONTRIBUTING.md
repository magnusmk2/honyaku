# Contributing

Bug reports and focused improvements are welcome. Before opening an issue, check that it applies to the latest
version and include your Hyprland version, GPU, model server and model, the relevant lines of
`journalctl --user -u honyaku -u honyaku-engine`, and a concise reproduction. Remove usernames, private paths, IP
addresses, API keys and screenshots of anything you do not want to publish.

For code changes:

1. Keep the overlay out of the way: it must not take the keyboard or affect other monitors.
2. Keep rules testable: parsing, prompt and decision logic belongs in `honyaku/core.py` with unit tests.
3. Run `python3 -I scripts/check_project.py` and `python3 -m unittest tests/test_core.py` before submitting, and the
   end-to-end suite in `tests/cachyos/` for changes to capture, overlay, engine or install.
4. Update `CHANGELOG.md`.

By submitting a contribution, you agree that it may be distributed under the GNU General Public License v3.0 in
this repository.
