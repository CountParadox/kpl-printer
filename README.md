# kpl-printer

Userspace Linux driver for Zebra's discontinued KPL (Kiosk Printer Language)
printers. It makes them look like a modern receipt printer and a driverless
network printer at the same time.

**Not yet tried on a real printer.** It was written from Zebra's manuals and
tested against the emulator in this package, which I wrote from the same manuals.

| Model | Basis | Print width |
|---|---|---|
| KR203 | programming manual | 72 mm (54 mm on 58/60 mm paper) |
| TTP 2110 / 2130 | technical manual | 72 mm |
| TTP 7030 | technical manual | 104 mm |
| TTP 2000 series, TTP 8200 | Zebra's old CUPS filter only | 72 / 216 mm |

## What it provides

| Service | Port | Use |
|---|---|---|
| ESC/POS | 9100 | Any receipt software: text, images, barcodes, QR codes, status |
| Raw KPL | 9101 | Bytes go to the printer unchanged, and replies come back |
| IPP Everywhere | 8631 | CUPS without a PPD |

The KR203 has no fonts or barcodes and accepts only rows of dots, so everything
is drawn on the computer. The kernel's `usblp` module handles USB.

After each page the driver asks the printer to confirm that the paper has moved.
It holds jobs while paper is out or the head is open, and reprints a page that
was interrupted.

## Install

    sudo apt install python3-venv fonts-dejavu-core
    sudo python3 -m venv /opt/kpl-printer
    sudo /opt/kpl-printer/bin/pip install .
    sudo cp packaging/70-kpl-printer.rules /etc/udev/rules.d/
    sudo cp packaging/kpl-printer.toml /etc/
    sudo cp packaging/kpl-printer.service /etc/systemd/system/
    sudo udevadm control --reload && sudo udevadm trigger
    sudo systemctl enable --now kpl-printer

Add it to CUPS:

    sudo lpadmin -p kiosk -E -v ipp://localhost:8631/ipp/print -m everywhere

If CUPS has already claimed the printer with a `usb://` queue, delete that queue;
only one program can hold the USB device. A `Dockerfile` is included too.

## Command line

    kplprint devices
    kplprint status
    kplprint image photo.jpg --rotate auto
    kplprint image logo.png -o preview.png      # preview, no paper used
    echo "Hello" | kplprint text
    kplprint escpos receipt.bin
    kplprint raw job.kpl
    kplprint param 7                            # read a parameter
    kplprint decode job.kpl outdir              # draw a KPL file as PNG

While the service is running, add `-d tcp://127.0.0.1:9101`.
Use `-d emulate:/tmp/out` to try everything with no printer.

## Limits

- ESC/POS page mode, stored (NV) logos, downloaded fonts, Asian double-byte text
  and PDF417 are not supported. Page mode content prints in the order received.
- Partial cuts become full cuts unless `allow_partial_cut` is set, because the
  presenter cannot hand over a receipt that is still attached.
- The services have no password and listen on localhost by default.
- Firmware loading is left out on purpose.

## Tests

    pip install .[test] && pytest

Set `KPL_FONT_DIR` if DejaVu Sans Mono is somewhere unusual.
