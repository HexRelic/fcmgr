# Colours and themes

The TUI uses the colours of your terminal, so normally there is nothing to set up.
This page is for your own colours, and for authors of programs that theme other programs.

- 📺 [Without a theme file](#without-a-theme-file)
- 🎨 [A theme file](#a-theme-file)
- 🧰 [For theming programs](#for-theming-programs)
- 🔧 [Environment variables](#environment-variables)

## Without a theme file

fcmgr asks the terminal for its text, its background and its ANSI colours, and draws with those. While the TUI runs it asks again every few seconds, so it follows when you change the terminal's theme.

Inside tmux, the accent colour is the one of the active pane's border. If tmux runs catppuccin on a catppuccin background, fcmgr uses the full palette. tmux has to let questions through to the terminal, or it keeps answering with the background it saw when you attached:

```bash
tmux set -g allow-passthrough on
```

A terminal that doesn't answer gets its own 16 ANSI colours. Some themes have colours that can't be read on their background. fcmgr makes those lighter or darker until they have a contrast of 4.5:1.

## A theme file

fcmgr reads `~/.config/fcmgr/theme.toml` (`$XDG_CONFIG_HOME/fcmgr/theme.toml`) when it starts and within two seconds of every change. It wins over the terminal and tmux.

```toml
name = "Christmas"          # shown on the Help page
background = "#173e2b"      # required: the background of your terminal
text = "#fff8e8"            # required

surface = "#24513a"         # buttons, fields and bars
selection = "#2f5f46"       # the selected row
border = "#3d6b52"
muted = "#9db8a5"           # labels and hints
accent = "#f2c14e"          # the active tab, titles, keys

red = "#dc535e"             # errors, Delete
green = "#6dac77"           # running, OK
yellow = "#f2c14e"          # warnings
cyan = "#7fc4e8"            # information
magenta = "#c68f82"         # these three appear in logs
orange = "#e88a55"
teal = "#8bd5ca"

buttons = "round"           # round, block or square
```

Colours are written as `"#rrggbb"`. Only `background` and `text` are required. What you leave out is mixed from those two, or taken from the terminal.

If the terminal has another background than the file says, fcmgr paints its own, so that all colours fit together. If the two are the same it leaves the background alone, and a transparent terminal stays transparent.

A file with a mistake isn't used. The TUI says what is wrong, and the Help page shows it too, next to where the colours come from.

## For theming programs

- Write the file aside and rename it into place. fcmgr notices by itself, so there is nothing to reload or restart.
- Take the terminal's background for `background`. Then nothing has to be painted.
- Delete the file to give the decision back to the terminal.
- Leave out what you don't know instead of guessing. fcmgr ignores keys it doesn't know, and will keep reading files in this format.
- To see that the file is accepted, look at the Help page of `fcmgr tui` under "Look".

## Environment variables

| Variable | Effect |
|---|---|
| `FCMGR_GLYPHS=round\|block\|plain` | the shape of the buttons, whatever the theme file says. `round` needs the Powerline glyphs of a Nerd Font |
| `FCMGR_PALETTE=ansi` | only the 16 ANSI colours: no theme file, no exact colours |
| `FCMGR_THEME=dark\|light` | overrides whether fcmgr takes the terminal for dark or light, which matters with ANSI colours |
