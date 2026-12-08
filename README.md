# Kindle Books

Kindle Books is an app for Windows computers. It puts e-books on a Kindle through a USB cable. It can also operate on a Mac with Python.

## What the app does

The app does these steps for each book:

- It examines the book file. It finds damaged files and books with DRM (copy protection).
- It gives the book a clear name, for example "Golden Son - Pierce Brown.epub".
- It changes the book to a format that the Kindle can read. The app uses Calibre to do this change.
- It copies the book to the Kindle. Then it compares the copy with the source file.
- It can move the source file from the Downloads folder to the trash.
- It can eject the Kindle safely.

The app finds the type of Kindle that you connect:

- A normal Kindle gets each book in the AZW3 format, in the "documents" folder. A normal Kindle cannot read an EPUB file that you copy through a USB cable.
- A Kindle with KOReader gets each book in the KOReader home folder. EPUB books stay in the EPUB format.

## Install the app on Windows

1. Download "KindleBooks-Windows.exe" from the [Releases page](../../releases/latest).
2. Download Calibre from <https://calibre-ebook.com/download>.
3. Install Calibre.
4. Start "KindleBooks-Windows.exe".
5. If Windows shows a warning about the app, tell Windows to start the app.

Note: Windows shows this warning because the app does not have a paid publisher certificate.

## Use the app on a Mac

Note: There is no Mac app to download. On a Mac, you start the app with Python. The developer did not test the app on a Mac.

1. Install Python 3 from <https://www.python.org/downloads/>.
2. Download Calibre from <https://calibre-ebook.com/download>.
3. Install Calibre.
4. Download "Source code (zip)" from the [Releases page](../../releases/latest).
5. Open the zip file.
6. Open the "Terminal" app.
7. Type `cd ` and drag the unzipped folder into the Terminal window, then push Return.
8. Type `python3 -m pip install send2trash`, then push Return.
9. Type `python3 kindle_books.py`, then push Return.

## Put books on the Kindle

1. If the Kindle shows KOReader, stop KOReader.
2. Connect the Kindle to the computer with a USB cable.
3. Wait until the Kindle shows the USB screen.
4. Start Kindle Books.
5. Select "Add books...".
6. Select the book files.
7. Examine the names in the column "Name on the Kindle".
8. To change a name, double-click the name.
9. Select "Send to Kindle".
10. Wait until each book shows "ON THE KINDLE".
11. Select "Eject Kindle".
12. Disconnect the USB cable.

Note: On a Kindle with KOReader, the app shows two options: "KOReader library" and "Kindle's own library".

## Limits

- The app does not operate with the Kindle Scribe and Kindle models from 2024 and after. These models do not show as a drive on the computer. For these models, use the [Send to Kindle](https://www.amazon.com/sendtokindle) service from Amazon.
- The app cannot read a book that has DRM.
- KOReader cannot read KFX books. To change a KFX book, Calibre must have the "KFX Input" plugin.

## For developers

The app is one Python file, `kindle_books.py`. It uses the Python standard library, Send2Trash and the Calibre command-line tools.

```
python -m pip install -r requirements.txt pytest
python -m pytest
python kindle_books.py
```

To make the Windows app:

```
python -m pip install pyinstaller
python -m PyInstaller --onefile --windowed --name KindleBooks kindle_books.py
```

## License

MIT. Refer to [LICENSE](LICENSE).
