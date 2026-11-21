# Working on Limegrove

Limegrove is a native GNOME television client. See [ARCHITECTURE.md](ARCHITECTURE.md) for more.

- Keep BBC service and manifest tests independent of PyGObject. The default test suite is offline and uses no accounts, credentials or signed production URLs.
- Derive BBC response fixtures from observed fields. Replace signed URLs and other sensitive data with local or reserved test values before saving a fixture.
- Treat selector and manifest metadata as distinct from decoded video properties and physical display output.
- Keep HTTP, XML and SQLite work off the GTK thread when it may block interactive input. Update GTK and GStreamer controls on the GTK main context.
- Run `python3 -m unittest discover -s tests`, `ruff check .` and `ruff format --check .` for changes. Use the relevant SDK or Flatpak checks in the README for changes to the player, UI or packaging.
