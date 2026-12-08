# Security policy

## Supported versions

Security fixes are made against the latest version on the default branch.

## Reporting a vulnerability

Please use GitHub's **Report a vulnerability** feature on this repository so the report is sent privately. Do not put
exploit details in a public issue. If private reporting is unavailable, contact the maintainer through the GitHub
profile associated with this repository and ask for a private channel.

Never include model server API keys or screenshots of private content in a report.

## What honyaku does

honyaku runs as your user: no root, no sudo. It captures the screen when you press its keybind and sends the text
read from it (and, with `vision` on, a downscaled picture of the screen) to the model server set in
`~/.config/honyaku/config.toml`. Point that at a server you trust; with a remote server, what is on your screen
leaves your machine. The engine host and the proxy listen on `127.0.0.1` only and have no authentication: any local
process running as any user can submit images to them. The control socket in `$XDG_RUNTIME_DIR` is mode 0600.
