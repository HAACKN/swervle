"""Peint une image dans l'éditeur de decals de Swervle."""

import argparse
from collections import defaultdict
import os
from pathlib import Path
import re
from urllib.parse import urlparse

from PIL import Image, ImageOps


EDITOR = '[aria-label="Decal editor"]'
CANVAS = "canvas.sce-pixel-canvas:visible"


def load_image(path: Path):
    with Image.open(path) as source:
        image = ImageOps.exif_transpose(source).convert("RGBA")
    alpha = image.getchannel("A")
    if alpha.getextrema()[1] < 128:
        raise ValueError("L’image ne contient aucun pixel suffisamment opaque.")
    return image.crop(alpha.getbbox())


def prepare_pixels(image: Image.Image, bounds: tuple[int, int], palette_size: int, pixel_art=False, *, enlarge=False):
    resampling = Image.Resampling.NEAREST if pixel_art else Image.Resampling.LANCZOS
    if enlarge:
        scale = min(bounds[0] / image.width, bounds[1] / image.height)
        size = (max(1, round(image.width * scale)), max(1, round(image.height * scale)))
        image = image.resize(size, resampling, reducing_gap=2.0)
    else:
        image = image.copy()
        image.thumbnail(bounds, resampling)
    opaque = [
        (x, y, (r, g, b))
        for y in range(image.height)
        for x in range(image.width)
        if (pixel := image.getpixel((x, y)))[3] >= 128
        for r, g, b, _ in [pixel]
    ]
    if not opaque:
        raise ValueError("L’image ne contient aucun pixel suffisamment opaque.")

    samples = Image.new("RGB", (len(opaque), 1))
    samples.putdata([color for _, _, color in opaque])
    colors = samples.quantize(colors=palette_size, method=Image.Quantize.MAXCOVERAGE).convert("RGB")
    palette_pixels = colors.load()
    groups = defaultdict(list)
    for index, (x, y, _) in enumerate(opaque):
        groups["#" + bytes(palette_pixels[index, 0]).hex()].append((x, y))
    return image.size, groups


def centered_pixels(grid, dimensions, groups):
    width, height = grid
    offset_x = (width - dimensions[0]) // 2
    offset_y = (height - dimensions[1]) // 2
    return {
        color: [(x + offset_x, y + offset_y) for x, y in cells]
        for color, cells in groups.items()
    }


def save_preview(path, grid, groups):
    preview = Image.new("RGBA", grid)
    for color, cells in groups.items():
        rgba = (*bytes.fromhex(color[1:]), 255)
        for cell in cells:
            preview.putpixel(cell, rgba)
    preview.resize((grid[0] * 8, grid[1] * 8), Image.Resampling.NEAREST).save(path)


def pixel_count(editor):
    status = editor.locator(".sce-status").inner_text()
    count = re.match(r"^([\d\s]+)\s+PIXELS\b", status.strip(), re.IGNORECASE)
    if count is None:
        raise RuntimeError(f"Compteur de pixels introuvable dans l’éditeur ({status!r}).")
    return int("".join(count[1].split()))


def read_grid(canvas):
    # Écarte le curseur de la première ligne avant de mesurer le damier.
    canvas.press("ArrowDown")
    canvas.press("ArrowDown")
    grid = canvas.evaluate("""async canvas => {
        await new Promise(resolve => requestAnimationFrame(resolve));
        const {width, height} = canvas;
        const context = canvas.getContext('2d');
        const row = context.getImageData(0, 0, width, 1).data;
        let tile = 1;
        while (tile < width && row[tile * 4] === row[0]) tile++;
        if (row[3] !== 255 || tile === width || width % tile || height % tile) return null;
        if (width <= tile * 3 || row[tile * 2 * 4 + (tile >= 5 ? 4 : 0)] !== row[0]) return null;
        return [width / tile, height / tile];
    }""")
    if grid is None:
        raise RuntimeError("Impossible de mesurer le damier du decal en plein écran.")
    return tuple(grid)


def read_painted_grid(canvas):
    # Mesure le déplacement du curseur entre deux cases, même si le motif couvre la première ligne.
    grid = canvas.evaluate("""async canvas => {
        const key = name => canvas.dispatchEvent(new KeyboardEvent('keydown', {
            key: name, bubbles: true, cancelable: true
        }));
        canvas.focus({preventScroll: true});
        const {width, height} = canvas;
        const context = canvas.getContext('2d');
        const firstRow = async () => {
            await new Promise(resolve => requestAnimationFrame(resolve));
            return context.getImageData(0, 0, width, 1).data;
        };
        for (let i = 0; i < width; i++) key('ArrowLeft');
        for (let i = 0; i < height; i++) key('ArrowUp');
        key('ArrowRight');
        const before = await firstRow();
        key('ArrowRight');
        const after = await firstRow();
        key('ArrowDown');
        key('ArrowDown');
        const border = before.findIndex((channel, index) => channel !== after[index]);
        const tile = Math.floor(border / 4);
        if (tile < 3 || width % tile || height % tile || width < 3 * tile) return null;
        return [width / tile, height / tile];
    }""")
    if grid is None:
        return read_grid(canvas)
    return tuple(grid)


def read_colors(canvas, grid, cells):
    return canvas.evaluate("""async (canvas, [width, height, cells]) => {
        await new Promise(resolve => requestAnimationFrame(resolve));
        const {data} = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height);
        const stepX = canvas.width / width;
        const stepY = canvas.height / height;
        return cells.map(([x, y]) => {
            const index = (Math.floor((y + 0.5) * stepY) * canvas.width
                + Math.floor((x + 0.5) * stepX)) * 4;
            return '#' + Array.from(data.subarray(index, index + 3), channel =>
                channel.toString(16).padStart(2, '0')).join('');
        });
    }""", [*grid, cells])


def remaining_pixels(canvas, grid, groups, current_count):
    expected = {cell: color for color, cells in groups.items() for cell in cells}
    coordinates = [(x, y) for y in range(grid[1]) for x in range(grid[0])]
    painted = set()
    for cell, color in zip(coordinates, read_colors(canvas, grid, coordinates)):
        x, y = cell
        background = "#d9d3c7" if (x + y) % 2 else "#ece6d8"
        if color == background:
            continue
        if expected.get(cell) != color:
            raise RuntimeError(f"Le brouillon contient une couleur inattendue à la case {cell}.")
        painted.add(cell)
    if len(painted) != current_count:
        raise RuntimeError("Le damier ne permet pas de vérifier tous les pixels déjà peints.")
    return {color: [cell for cell in cells if cell not in painted] for color, cells in groups.items()}


def key_cells(canvas, grid, cells):
    # L’éditeur utilise les flèches pour déplacer son curseur et Espace pour appliquer l’outil.
    canvas.evaluate("""(canvas, [width, height, cells]) => {
        const key = name => canvas.dispatchEvent(new KeyboardEvent('keydown', {
            key: name, bubbles: true, cancelable: true
        }));
        canvas.focus({preventScroll: true});
        for (let i = 0; i < width; i++) key('ArrowLeft');
        for (let i = 0; i < height; i++) key('ArrowUp');
        let x = 0;
        let y = 0;
        for (const [nextX, nextY] of cells) {
            while (x < nextX) { key('ArrowRight'); x++; }
            while (x > nextX) { key('ArrowLeft'); x--; }
            while (y < nextY) { key('ArrowDown'); y++; }
            while (y > nextY) { key('ArrowUp'); y--; }
            key(' ');
        }
    }""", [*grid, cells])


def paint(editor, canvas, grid, groups, initial_count=0):
    editor.get_by_role("button", name="Pencil (B)", exact=True).click()
    editor.locator('input[type="range"][aria-label="Brush size"]').evaluate("""brush => {
        brush.value = '1';
        brush.dispatchEvent(new Event('input', {bubbles: true}));
    }""")

    color_field = editor.get_by_role("textbox", name="Paint colour hex", exact=True)
    expected_count = initial_count
    for hex_color, cells in groups.items():
        if not cells:
            continue
        color_field.fill(hex_color)
        color_field.press("Tab")
        key_cells(canvas, grid, cells)
        expected_count += len(cells)
        actual_count = pixel_count(editor)
        if actual_count != expected_count:
            raise RuntimeError(f"Swervle compte {actual_count} pixels, {expected_count} attendus.")


def verify(canvas, grid, groups):
    expected = {cell: color for color, cells in groups.items() for cell in cells}
    for cell, actual_color in zip(expected, read_colors(canvas, grid, list(expected))):
        if actual_color != expected[cell]:
            raise RuntimeError(f"La couleur affichée diffère à la case {cell}.")


def open_editor(browser, connected):
    if not connected:
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        page.goto("https://swervle.com/", wait_until="domcontentloaded")
        return page

    tabs = [
        page for context in browser.contexts for page in context.pages
        if urlparse(page.url).hostname == "swervle.com"
    ]
    if not tabs:
        raise RuntimeError("Aucun onglet Swervle ouvert dans le Chrome connecté.")
    if len(tabs) == 1:
        return tabs[0]
    for number, page in enumerate(tabs, 1):
        names = page.locator(f'{EDITOR} input[aria-label="Name"]:visible')
        name = f" · {names.input_value()}" if names.count() == 1 else ""
        print(f"{number}. {page.title()}{name}")
    choice = input("Numéro de l’onglet du decal à peindre : ").strip()
    if not choice.isdecimal() or not 1 <= int(choice) <= len(tabs):
        raise ValueError("Numéro d’onglet invalide.")
    return tabs[int(choice) - 1]


def chrome_local_endpoint():
    local_data = os.environ.get("LOCALAPPDATA")
    if not local_data:
        raise RuntimeError("La détection de Chrome local est disponible sur Windows. Utilise --playwright ou --cdp.")
    port_file = Path(local_data) / "Google/Chrome/User Data/DevToolsActivePort"
    try:
        port, endpoint, *_ = port_file.read_text(encoding="utf-8").splitlines()
        if not port.isdecimal() or not re.fullmatch(r"/devtools/browser(?:/[\w-]+)?", endpoint):
            raise ValueError("Adresse DevTools invalide.")
    except (OSError, ValueError) as error:
        raise RuntimeError("Chrome n’a pas fourni d’adresse DevTools dans son profil local.") from error
    return f"ws://127.0.0.1:{port}{endpoint}"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("--grid", type=int, help="Grille attendue. Avec --preview, 64 par défaut.")
    parser.add_argument("--size", type=int, help="Limite la taille du motif en cases. Par défaut, le motif s’adapte à toute la grille.")
    parser.add_argument("--colors", type=int, default=12)
    parser.add_argument("--pixel-art", action="store_true", help="Conserve les contours en escalier d’un pixel art.")
    parser.add_argument("--name", help="Nom à donner au brouillon après la peinture.")
    parser.add_argument("--resume", action="store_true", help="Reprend un brouillon vérifié du même motif.")
    parser.add_argument("--preview", type=Path, help="Génère un aperçu PNG sans ouvrir le navigateur.")
    browser_group = parser.add_mutually_exclusive_group()
    browser_group.add_argument("--playwright", action="store_true", help="Ouvre un Chromium séparé. Par défaut, utilise le Chrome local déjà ouvert.")
    browser_group.add_argument("--browser", help="Ouvre un navigateur séparé à partir de cet exécutable Chrome ou Chromium.")
    browser_group.add_argument("--cdp", help="Adresse DevTools d’une session Chrome autorisée, par exemple http://127.0.0.1:9222.")
    browser_group.add_argument("--chrome-local", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (args.grid is not None and args.grid < 1
            or args.size is not None and args.size < 1
            or not 1 <= args.colors <= 256):
        parser.error("--size et --grid doivent être positifs, et --colors entre 1 et 256.")

    def prepare(grid):
        if args.size is not None and args.size > min(grid):
            raise ValueError(f"Le motif de {args.size} cases dépasse la grille de {grid[0]} × {grid[1]}.")
        bounds = grid if args.size is None else (args.size, args.size)
        dimensions, colors = prepare_pixels(image, bounds, args.colors, args.pixel_art, enlarge=args.size is None)
        print(f"Motif {dimensions[0]} × {dimensions[1]}, grille {grid[0]} × {grid[1]}, "
              f"{sum(map(len, colors.values()))} cases peintes, {len(colors)} couleurs.")
        return centered_pixels(grid, dimensions, colors)

    try:
        image = load_image(args.image)
        if args.preview:
            grid = (args.grid or 64,) * 2
            if args.preview.resolve() == args.image.resolve():
                raise ValueError("Choisis un chemin différent de celui de l’image source pour l’aperçu.")
            save_preview(args.preview, grid, prepare(grid))
            return

        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        separate_browser = args.playwright or args.browser is not None
        endpoint = None if separate_browser else args.cdp or chrome_local_endpoint()
        with sync_playwright() as playwright:
            try:
                if endpoint:
                    browser = playwright.chromium.connect_over_cdp(endpoint, timeout=45000)
                else:
                    browser = playwright.chromium.launch(headless=False, executable_path=args.browser)
                page = open_editor(browser, bool(endpoint))
                page.bring_to_front()
                target = "le brouillon à reprendre" if args.resume else "le decal à remplacer"
                input(f"Ouvre {target}, puis appuie sur Entrée ici. ")
                if urlparse(page.url).hostname != "swervle.com":
                    raise RuntimeError("L’onglet sélectionné n’est plus sur Swervle.")
                full_screen = page.locator(EDITOR).get_by_role("button", name="Edit this item full screen", exact=True)
                if full_screen.is_visible():
                    full_screen.click()
                editor = page.locator(EDITOR).filter(has=page.locator(CANVAS))
                canvas = editor.locator(CANVAS)
                canvas.wait_for(timeout=5000)
                if editor.get_attribute("data-selecting") == "true":
                    canvas.press("Escape")
                current_count = pixel_count(editor)
                replacing = current_count > 0 and not args.resume
                if replacing:
                    canvas.press("Control+a")
                    if editor.get_attribute("data-selecting") != "true":
                        raise RuntimeError("Impossible de sélectionner l’ancien dessin dans Swervle.")
                    canvas.press("Delete")

                try:
                    if replacing and pixel_count(editor) != 0:
                        raise RuntimeError("L’ancien dessin n’a pas été entièrement effacé.")
                    grid = read_painted_grid(canvas) if args.resume and current_count else read_grid(canvas)
                    if args.grid and grid != (args.grid, args.grid):
                        raise RuntimeError(f"Grille détectée de {grid[0]} × {grid[1]}, grille attendue de {args.grid} × {args.grid}.")
                    groups = prepare(grid)
                except Exception:
                    if replacing and pixel_count(editor) != current_count:
                        canvas.press("Control+z")
                        if editor.get_attribute("data-selecting") == "true":
                            canvas.press("Escape")
                        if pixel_count(editor) != current_count:
                            raise RuntimeError("Impossible de rétablir l’ancien dessin dans Swervle.")
                    raise

                if replacing:
                    print(f"Ancien dessin effacé ({current_count} pixels).")
                    current_count = 0
                pending = remaining_pixels(canvas, grid, groups, current_count) if current_count else groups
                paint(editor, canvas, grid, pending, current_count)
                verify(canvas, grid, groups)
                if args.name:
                    editor.get_by_role("textbox", name="Name", exact=True).fill(args.name)
                print("Motif vérifié. Clique sur SAVE dans Swervle si le rendu te convient.")
                if not endpoint:
                    input("Entrée pour fermer le navigateur de test. ")
            except PlaywrightError as error:
                if not endpoint:
                    input("Peinture interrompue. Entrée pour fermer le navigateur de test. ")
                message = str(error)
                if endpoint:
                    message = message.replace(endpoint, "[Chrome local]")
                raise RuntimeError(message) from error
            except RuntimeError:
                if not endpoint:
                    input("Peinture interrompue. Entrée pour fermer le navigateur de test. ")
                raise
    except (OSError, ValueError, RuntimeError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
