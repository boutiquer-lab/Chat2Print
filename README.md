# Chat2Print

[한국어](README.ko.md) · [日本語](README.ja.md)

Describe an object in **Claude** or **ChatGPT**, check it in 3D inside the chat, and print it on your own Bambu Lab printer.

<p>
<img src="docs/viewer.png" height="420" alt="The sliced model shown in 3D inside the chat">
<img src="docs/settings-en.png" height="420" alt="The settings page with two printers">
</p>

## What it does
- **Make and print from the chat**, on a phone or a computer. The AI writes the model in OpenSCAD; Bambu Studio slices it on your PC.
- **Look inside before printing**: a 3D view of the sliced result, layer by layer.
- **Print your own files**: STL, 3MF and OBJ (one color, up to 100 MB).
- **Up to 4 colors** with the AMS, matched to the spools that are loaded.
- **Rearrange beds (plates) by asking**: move an object to a new bed, combine models on one bed, or make several copies. Beds are printed one at a time.
- **Live camera, photos, status, pause, resume and stop** from the chat.
- **Pauses before a layer you choose**, so you can drop in a magnet or a nut and carry on.
- **Looks at the bed with the camera** before printing, and **adds supports by itself** where a model hangs in the air.
- **Help in the chat**: ask the AI how to set something up.
- Screens in English, Korean and Japanese.

## What you need
- A Windows 10 or 11 PC that stays on, on the same network as the printer
- A Bambu Lab printer with an AMS, a 0.4 mm nozzle, and PLA or PETG (TPU 95A from the external spool):

  | Printer | Status |
  |---|---|
  | **P1S, A2L** | Tested on real printers |
  | **X1C, P1P, A1, A1 mini** | Experimental: slicing is tested, printing is not. No camera on the X1C yet. |

  Own one of the experimental printers? Start with something small, stay next to it, and [tell us how it went](https://github.com/boutiquer-lab/Chat2Print/issues). Never post access codes, serial numbers or your `data` folder.
- PETG is new and uses the generic PETG profile from Bambu Studio; it has not been test-printed yet, so start with something small.
- The external spool and TPU 95A are also new: one colour only, and no TPU on the P1P. They have not been test-printed yet, so stay close for the first few layers.
- [Bambu Studio](https://bambulab.com/en/download/studio) and [Tailscale](https://tailscale.com/download), installed and signed in where needed
- A Claude or ChatGPT plan that allows custom connectors (MCP)

## Set up
1. On the printer, open the network settings and turn on **LAN Only**, then **Developer Mode**. Do this while nothing is printing.
2. Download this project (**Code → Download ZIP**), extract it to `C:\Chat2Print` (not Downloads, Desktop or Documents; the service cannot read those), and run **install.bat**. It downloads about 200 MB the first time.
3. Click the new icon near the clock. Under **Add a printer**, enter the IP address and access code shown on the printer.
4. Copy the address from the settings page and add it as a custom connector in Claude or ChatGPT, using OAuth. Enter the 6-digit code from the settings page when asked.
5. In the chat, ask: *"What is my printer's status?"*

To update, download the new version over the same folder and run install.bat again. To remove it, run uninstall.bat.

## Before you use it
- **Developer Mode turns off Bambu Cloud and the Bambu Handy app** for that printer. Anyone on your network who has the access code can control it.
- **The PC gets a public address** through Tailscale Funnel. Only AI apps you approved with a 6-digit code can use it. The settings page opens only on the PC itself.
- **A connected AI can start and stop prints.** It is told to ask for your approval and a clear bed first, but no software can see everything. Do not leave a printer running unattended without the usual fire precautions.
- Access codes and login data stay in the `data` folder on your PC. Never share that folder.
- Phone alerts through ntfy.sh are off unless you turn them on.

This is a hobby project, provided **without any warranty**. It is not affiliated with or endorsed by Bambu Lab, Anthropic, OpenAI or Tailscale. Product names belong to their owners.

## For developers
Python 3.13. `app.py` runs the MCP server (127.0.0.1:8766) and the settings page (127.0.0.1:8767); `service.py` wraps it as a Windows service. Printer settings are read from the installed Bambu Studio and are not included here. Run every test with `sh tests/run_tests.sh`; nothing is sent to a printer. Code comments and the instructions given to the AI are in Korean.

To add a printer model, add it to `MODELS` in `machines.py`. Set `tested=True` only after printing on the real machine.

## Support
Chat2Print is free. A way to buy the author a coffee will be added here.

## License
[GNU AGPL v3](LICENSE). If you change it and distribute it or offer it as a service, you must publish your source too.

---
Built with the help of [Claude Code](https://claude.com/claude-code) and tested on a real P1S and A2L.
