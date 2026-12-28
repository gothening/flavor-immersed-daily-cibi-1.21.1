"""Build and verify Cibi resources against the approved FID archive."""

import argparse
import sys
if __package__:
    from . import zhejiang
else:
    import zhejiang
import base64
import copy
import hashlib
import html
import io
import json
from pathlib import Path
import re
from zipfile import ZipFile

from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
MOD = "flavor_immersed_daily_cibi"
FID = "flavor_immersed_daily"
ASSETS = ROOT / "src/main/resources/assets" / MOD
RECIPES = ROOT / "src/main/resources/data" / MOD / "recipe"
MASKS = ROOT / "tools/masks"
SIZE = (16, 16)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def json_text(value):
    return json.dumps(value, indent=2, ensure_ascii=False) + "\n"


def write(path, payload):
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    if not path.is_file() or path.read_bytes() != payload:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)


def png_bytes(image):
    buf = io.BytesIO()
    image.save(buf, format="PNG")
    return buf.getvalue()


def open_png(payload):
    with Image.open(io.BytesIO(payload)) as image:
        require(image.format == "PNG", "Expected PNG")
        return image.convert("RGBA")


def fid_asset(path):
    return f"assets/{FID}/{path}"


ARGO = FID + "_argo"
VANILLA = {"apple": "苹果", "sweet_berries": "甜浆果", "melon_slice": "西瓜片", "chicken": "生鸡肉"}


def verify_item(base, item):
    namespace, path = item.split(":", 1)
    if namespace == "minecraft" and path in VANILLA:
        return
    if namespace == ARGO:
        require(item in argo_items, item)
        return
    require(namespace == FID, f"Non-FID ingredient: {item}")
    compiled = b"\x01" + len(path).to_bytes(2, "big") + path.encode("ascii")
    require(any(compiled in base.read(f"com/{FID}/all/{registry}.class")
                for registry in ("ModItems", "ModBlocks")), f"Unknown FID ID: {item}")
    require(fid_asset(f"models/item/{path}.json") in base.namelist(), f"Missing model: {item}")


def approved_variant(row, base, cookware):
    id_ = row["id"]
    require(re.fullmatch(r"[a-z0-9_]+", id_), f"Invalid registry path: {id_}")
    for key in ("prototype", "from", "to", "harvest"):
        verify_item(base, row[key])
    require(row["from"] != row["to"], f"{id_}: ingredient already unchanged")
    archive = base if row["recipe"].startswith("data/flavor_immersed_daily/") else cookware
    original_recipe = json.loads(archive.read(row["recipe"]))
    require(original_recipe["type"] in ("fidworkblock:cooking", "minecraft:crafting_shapeless")
            and original_recipe["result"]["id"] == row["prototype"]
            and original_recipe["ingredients"][row["slot"]] == {"item": row["from"]},
            f"{id_}: source recipe differs from the approved template")
    recipe = copy.deepcopy(original_recipe)
    recipe["ingredients"][row["slot"]]["item"] = row["to"]
    if "jam" in row:
        verify_item(base, row["jam"])
        require(original_recipe["ingredients"][1] == {"item": FID + ":strawberryjam"}, id_)
        recipe["ingredients"][1]["item"] = row["jam"]
    for change in row.get("more", []):
        verify_item(base, change["to"])
        slot = recipe["ingredients"][change["slot"]]
        require(slot == {"item": change["from"]}, id_)
        slot["item"] = change["to"]
    if row.get("argo"):
        recipe["neoforge:conditions"] = [{"type": "neoforge:mod_loaded", "modid": ARGO}]
    recipe["result"]["id"] = f"{MOD}:{id_}"

    model_source = row["to"] if row.get("ingredient_model") else row["prototype"]
    short = model_source.split(":", 1)[1]
    original_model = json.loads(base.read(fid_asset(f"models/item/{short}.json")))
    require(original_model["parent"] == "minecraft:item/generated"
            and original_model["textures"] == {"layer0": f"{FID}:item/{short}"}
            and (fid_asset(f"blockstates/{short}.json") in base.namelist()) == ("block" in row)
            and row["texture"] == fid_asset(f"textures/item/{short}.png"),
            f"{id_}: unsupported source model")
    model = copy.deepcopy(original_model)
    model["textures"]["layer0"] = f"{MOD}:item/{id_}"

    original_png = base.read(row["texture"])
    require(hashlib.sha256(original_png).hexdigest() == row["texture_sha256"],
            f"{id_}: original texture hash mismatch")
    original = open_png(original_png)
    require(original.size == SIZE, f"{id_}: unexpected original dimensions")
    edits = {}
    mask = Image.new("1", SIZE)
    for group in row["palette"]:
        before = tuple(bytes.fromhex(group["from"]))
        after = tuple(bytes.fromhex(group["to"]))
        require(len(before) == len(after) == 4 and before[3] in (0, 255) and after[3] == 255 and before != after,
                f"{id_}: invalid ingredient pixel")
        for x, y in group["pixels"]:
            require(0 <= x < SIZE[0] and 0 <= y < SIZE[1] and (x, y) not in edits,
                    f"{id_}: invalid mask point {(x, y)}")
            require(original.getpixel((x, y)) == before, f"{id_}: source RGBA differs at {(x, y)}")
            edits[x, y] = after
            mask.putpixel((x, y), 255)
    require(0 < len(edits) < SIZE[0] * SIZE[1], f"{id_}: mask must be local and nonempty")
    return original_png, original, edits, mask, recipe, model, original_recipe


def ingredients_match(slot, item, tags, seen=frozenset()):
    if isinstance(slot, list):
        return any(ingredients_match(choice, item, tags, seen) for choice in slot)
    if not isinstance(slot, dict):
        return False
    if slot.get("item") == item:
        return True
    tag = slot.get("tag")
    if tag is None or tag in seen:
        return False
    for member in tags.get(tag, ()):
        if isinstance(member, dict):
            member = member["id"]
        if member == item or (member.startswith("#")
                              and ingredients_match({"tag": member[1:]}, item, tags, seen | {tag})):
            return True
    return False


def load_recipe_data(archives):
    recipes = {}
    tags = {}
    for archive in archives:
        for path in sorted(archive.namelist()):
            if re.fullmatch(r"data/[^/]+/recipe/.+\.json", path):
                recipes[path] = json.loads(archive.read(path))
            if match := re.fullmatch(r"data/([^/]+)/tags/item/(.+)\.json", path):
                tag = ":".join(match.groups())
                content = json.loads(archive.read(path))
                if content.get("replace"):
                    tags[tag] = []
                tags.setdefault(tag, []).extend(content["values"])
    return recipes, tags


def verify_input_conflicts(recipe, recipes, tags):
    device = recipe.get("appliance", "")
    items = [slot["item"] for slot in recipe["ingredients"]]
    for path, existing in recipes.items():
        if existing.get("type") != recipe["type"] or existing.get("appliance", "") not in ("", device):
            continue
        slots = existing.get("ingredients", ())
        if len(slots) != len(items):
            continue
        def matches(index, remaining):
            if index == len(slots):
                return True
            return any(ingredients_match(slots[index], item, tags)
                       and matches(index + 1, remaining[:i] + remaining[i+1:])
                       for i, item in enumerate(remaining) if item not in remaining[:i])
        require(not matches(0, items),
                f"{recipe['result']['id']}: conflicting inputs in {path}")


def check_recipe_file(path, original, expected, row):
    recipe = json.loads(path.read_bytes())
    require(recipe == expected, f"{path.name}: recipe does not match the approved substitutions")
    restored = copy.deepcopy(recipe)
    restored["ingredients"][row["slot"]]["item"] = row["from"]
    if "jam" in row:
        restored["ingredients"][1] = original["ingredients"][1]
    for change in row.get("more", []):
        restored["ingredients"][change["slot"]]["item"] = change["from"]
    if row.get("argo"):
        del restored["neoforge:conditions"]
    restored["result"]["id"] = row["prototype"]
    require(restored == original, f"{path.name}: unexpected recipe field changed")


def compare_pixels(original, actual, mask, edits):
    require(original.size == actual.size == mask.size, "Image dimensions differ")
    diff = Image.new("RGBA", original.size)
    changed = set()
    for y in range(original.height):
        for x in range(original.width):
            point = x, y
            before, after = original.getpixel(point), actual.getpixel(point)
            if before == after:
                continue
            require(mask.getpixel(point) != 0 and after == edits.get(point),
                    f"Unexpected pixel modification at {point}")
            if before[3] != after[3]:
                require(original.size == SIZE and before[3] == 0 and after[3] == 255 and y < 8
                        and any(original.getpixel((nx, y + 1))[3] == 255
                                for nx in range(max(0, x - 1), min(16, x + 2))),
                        f"Detached or invalid food contour at {point}")
            changed.add(point)
            diff.putpixel(point, (255, 180, 32, 255))
    require(len(changed) < original.getchannel("A").histogram()[255], "Entire opaque texture replaced")
    require(changed and changed == edits.keys(), "Pixel differences do not equal the approved mask")
    return diff, len(changed)


def content_image(payload, caption):
    src = base64.b64encode(payload).decode("ascii")
    label = html.escape(caption)
    return (f'<figure><img src="data:image/png;base64,{src}" alt="{label}" width="128" height="128">'
            f"<figcaption>{label}</figcaption></figure>")


def preview_card(row, original, texture, diff, names):
    title = html.escape(row["zh_cn"])
    english = html.escape(row["en_us"])
    prototype, before, after = (html.escape(re.sub("§.", "", names[f"item.{row[key].replace(':', '.')}"]))
                                for key in ("prototype", "from", "to"))
    for change in row.get("more", []):
        pair = [html.escape(names["item." + change[k].replace(":", ".")]) for k in ("from", "to")]
        line = " → ".join(pair)
        if line not in after and pair != [before, after.split("<br>")[0]]:
            after += "<br>" + line
    if row.get("ingredient_model"):
        prototype = f"{prototype}（模型与贴图取自{after}）"
    images = "\n".join(content_image(payload, label) for payload, label in
                       ((original, "原贴图"), (texture, "新贴图"), (diff, "像素差异")))
    if "jam" in row:
        after += "<br>草莓果酱 → " + html.escape(names["item." + row["jam"].replace(":", ".")])
    if row.get("argo"):
        after += "<br>需安装 Argo"
    return (f'<article>\n<h2>{title} <span lang="en">{english}</span></h2>\n'
            f'<p class="prototype">原型&nbsp; {prototype}</p>\n<div class="images">\n{images}\n</div>\n'
            f'<p class="ingredient">{before} <span aria-hidden="true">→</span> {after}</p>\n</article>')


def verify_project_files(variants, locales, recipe_names, generate):
    manifest = (ROOT / f"src/main/java/com/{MOD}/Cibi.java").read_text(encoding="utf-8")
    java = ROOT / f"src/main/java/com/{MOD}/Cibi.java"
    entries = []
    for row in variants:
        saturation = {2: "0.8", 4: "0.3", 5: "0.4", 6: "0.5"}.get(row["nutrition"], "0.6")
        prototype = row["prototype"].split(":")[1] if "block" in row else ""
        optional = "".join(', "' + mod + '"' for mod in row["required_mods"])
        entries.append(f'            dish("{row["id"]}", {row["nutrition"]}, {saturation}F, "{prototype}"{optional})')
    start = manifest.index("            dish(")
    end = manifest.index("\n    );", start)
    expected_java = manifest[:start] + ",\n".join(entries) + manifest[end:]
    if generate:
        write(java, expected_java)
    require(java.read_text(encoding="utf-8") == expected_java, "Registration list differs")
    for lang, expected in locales.items():
        require(json.loads((ASSETS / f"lang/{lang}.json").read_bytes()) == expected,
                f"Incorrect translations: {lang}")
    expected_ids = {row["id"] for row in variants}
    for directory, extension, allowed in ((ASSETS / "models/item", ".json", expected_ids),
                                          (ASSETS / "textures/item", ".png", expected_ids),
                                          (MASKS, ".png", {r["id"] for r in variants if "pixels" not in r}),
                                          (RECIPES, ".json", recipe_names)):
        names = {p.relative_to(directory).as_posix().removesuffix(extension)
                 for p in directory.rglob(f"*{extension}")}
        require(names == allowed, f"Unexpected or missing variant files under {directory}: {names ^ allowed}")


def verify_harvests(recipes, tags, variants):
    paths = json.loads((ROOT / "tools/harvests.json").read_bytes())
    outputs = {row["id"] for row in variants}
    inputs = {}
    for recipe in recipes.values():
        result = recipe.get("result")
        if not isinstance(result, dict) or "id" not in result:
            continue
        output = result["id"].split(":")[-1]
        if result["id"] != (MOD if output in outputs else FID) + ":" + output:
            continue
        slots = recipe.get("ingredients", list(recipe.get("key", {}).values()))
        if "ingredient" in recipe:
            slots = [recipe["ingredient"]]
        inputs.setdefault(output, []).extend(slots)
    for harvest, routes in paths.items():
        if not routes:
            require(harvest == "tangerine_1", harvest)
            print("Uncovered harvest:", harvest)
            continue
        require(len({path[-1] for path in routes}) >= 2, harvest)
        for route in routes:
            previous = harvest
            for product in route:
                require(any(ingredients_match(slot, previous if ":" in previous else FID + ":" + previous, tags)
                            for slot in inputs.get(product, [])), f"{previous} -> {product}")
                previous = product


def placed_resources(base, row, generate):
    key = row["id"]
    source = row["prototype"].split(":")[1]
    def save(path, data):
        if generate:
            write(path, data)
        require(path.read_bytes() == data, str(path))

    image = open_png(base.read(fid_asset(f"textures/block/{source}.png")))
    mask = Image.new("1", image.size)
    edits = {}
    for group in row["block"]:
        for point in group["pixels"]:
            xy = tuple(point)
            require(bytes(image.getpixel(xy)).hex() == group["from"], key)
            edits[xy] = tuple(bytes.fromhex(group["to"]))
            mask.putpixel(xy, 255)
    save(MASKS.parent / "block_masks" / (key + ".png"), png_bytes(mask))
    placed = image.copy()
    for xy, color in edits.items():
        placed.putpixel(xy, color)
    path = ASSETS / "textures/block" / (key + ".png")
    save(path, png_bytes(placed))
    compare_pixels(image, open_png(path.read_bytes()), mask, edits)
    paths = [f"blockstates/{source}.json"] + [f"models/block/{source}_stage{i}.json" for i in range(3)]
    for rel in paths + [f"data/{FID}/loot_table/blocks/{source}.json"]:
        loot = rel.startswith("data/")
        text = base.read(rel if loot else fid_asset(rel)).decode()
        for prefix in ("block/", ""):
            text = text.replace(f"{FID}:{prefix}{source}", f"{MOD}:{prefix}{key}")
        obj = json.loads(text)
        if loot and row["required_mods"]:
            obj["neoforge:conditions"] = [{"type": "neoforge:mod_loaded", "modid": mod}
                                          for mod in row["required_mods"]]
        dest = RECIPES.parent / "loot_table/blocks" / (key + ".json") if loot else ASSETS / rel.replace(source, key)
        save(dest, json_text(obj).encode())


def run(fid_path, generate):
    manifest = json.loads((ROOT / "tools/variants.json").read_bytes())
    fid = fid_path.read_bytes()
    require(hashlib.sha256(fid).hexdigest() == manifest["fid_sha256"], "Use the audited FID 2026.11.26 JAR")
    extra_cards = []
    extras = {}
    global argo_items
    with ZipFile(next(fid_path.parent.glob("flavor_immersed_daily_argo-*.jar"))) as argo:
        argo_names = json.loads(argo.read(f"assets/{ARGO}/lang/zh_cn.json"))
        registry = b"".join(argo.read(x) for x in argo.namelist() if x.endswith("/ModItems.class"))
        argo_items = {ARGO + ":" + x.split(".")[-1] for x in argo_names
                      if x.startswith("item." + ARGO + ".") and x.split(".")[-1].encode() in registry
                      and "assets/" + ARGO + "/models/item/" + x.split(".")[-1] + ".json" in argo.namelist()}
    with ZipFile(io.BytesIO(fid)) as base:
        nested = base.read(manifest["cookware_entry"])
        require(hashlib.sha256(nested).hexdigest() == manifest["cookware_sha256"], "Cookware archive differs")
        names = json.loads(base.read(fid_asset("lang/zh_cn.json")))
        names.update(argo_names)
        names.update({"item.minecraft." + k: v for k, v in VANILLA.items()})
        with ZipFile(io.BytesIO(nested)) as cookware:
            upstream, tags = load_recipe_data((base, cookware))
            for addon in fid_path.parent.glob("*flavor_immersed_daily_*.jar"):
                if MOD in addon.name:
                    continue
                with ZipFile(addon) as other:
                    more_recipes, more_tags = load_recipe_data([other])
                    upstream.update(more_recipes)
                    for key, values in more_tags.items():
                        tags.setdefault(key, []).extend(values)
            variants = manifest["variants"]
            for key in ("id", "zh_cn", "en_us"):
                require(len({row[key].casefold() for row in variants}) == len(variants), f"Duplicate {key}")
            require(sum(row["group"] < 6 and not row.get("argo") for row in variants) >= 100,
                    "Base menu below minimum")
            jams = {key[5:].replace(".", ":", 1) for key, label in names.items()
                    if key.startswith("item.") and label.endswith("果酱")}
            rolls = [row["jam"] for row in variants if "jam" in row]
            require(len(set(rolls)) == len(rolls) and set(rolls) == jams - {FID + ":strawberryjam"},
                    "Fruit jam and roll coverage differs")
            for row in variants:
                require(row["zh_cn"] not in names.values(), row["zh_cn"])
                needed = any(x["to"].startswith(ARGO + ":") for x in [row] + row.get("more", []))
                require(needed == row.get("argo", False), row["id"])
            plan = [(row, approved_variant(row, base, cookware)) for row in variants]
            for row, (_, _, _, _, recipe, _, _) in plan:
                rel = f"data/{MOD}/recipe/{row['id']}.json"
                require(rel not in upstream, f"Existing recipe path: {rel}")
                verify_input_conflicts(recipe, upstream, tags)
                upstream[rel] = recipe

            for entry in manifest["seasonings"]:
                archive = cookware if entry["recipe"].startswith("data/fidworkblock/") else base
                original = json.loads(archive.read(entry["recipe"]))
                recipe = copy.deepcopy(original)
                for key in ("from", "to"):
                    verify_item(base, entry[key])
                slot = recipe["ingredients"].index({"item": entry["from"]})
                recipe["ingredients"][slot]["item"] = entry["to"]
                verify_input_conflicts(recipe, upstream, tags)
                key = entry["id"]
                require(key not in extras, key)
                extras[key] = recipe
                upstream[key] = recipe
                product = recipe["result"]["id"].split(":")[1]
                def label(value):
                    suffix = "." + FID + "." + value.split(":")[-1]
                    return html.escape(names.get("item" + suffix) or names["block" + suffix])
                icon = content_image(base.read(fid_asset(f"textures/item/{product}.png")), label(product))
                extra_cards.append(f'<article>{icon}<p>{label(entry["from"])} → {label(entry["to"])}</p>'
                                   '<p>仅新增配方，产物不变</p></article>')
            for row in variants:
                row["required_mods"] = [ARGO] if row.get("argo") else []
            additions, categories = zhejiang.expand(sys.modules[__name__], fid_path, base, names, upstream, tags, generate)
            all_rows = variants + additions
            require(len({r["id"] for r in all_rows}) == len(all_rows), "Duplicate registration")
            verify_harvests(upstream, tags, variants)
            for row in all_rows:
                if "block" in row:
                    placed_resources(base, row, generate)
            for key, recipe in extras.items():
                path = RECIPES / (key + ".json")
                if generate:
                    write(path, json_text(recipe))
                require(json.loads(path.read_bytes()) == recipe, key)

    locales = {"zh_cn": {f"itemGroup.{MOD}.main": "烟火南山：有味是清欢"},
               "en_us": {f"itemGroup.{MOD}.main": "Flavor Immersed Daily: Cibi"}}
    for lang, values in locales.items():
        values.update({f"item.{MOD}.{row['id']}": row[lang] for row in all_rows})
        values.update({f"block.{MOD}.{row['id']}": row[lang] for row in all_rows if "block" in row})
        if generate:
            write(ASSETS / f"lang/{lang}.json", json_text(values))

    cards = [[] for _ in range(9)]
    seen_pixels = {open_png((ASSETS / "textures/item" / (r["id"] + ".png")).read_bytes()).tobytes()
                   for r in additions}
    require(len(seen_pixels) == len(additions), "Repeated regional texture")
    if generate:
        for row, (_, _, _, approved_mask, _, _, _) in plan:
            write(MASKS / f"{row['id']}.png", png_bytes(approved_mask))
    for row, (original_png, original, edits, approved_mask, recipe, model, original_recipe) in plan:
        id_ = row["id"]
        with Image.open(MASKS / f"{id_}.png") as saved_mask:
            require(saved_mask.format == "PNG" and saved_mask.mode == "1"
                    and saved_mask.size == approved_mask.size
                    and saved_mask.tobytes() == approved_mask.tobytes(),
                    f"{id_}: mask altered since approval")
            mask = saved_mask.copy()
        texture_path = ASSETS / f"textures/item/{id_}.png"
        model_path = ASSETS / f"models/item/{id_}.json"
        recipe_path = RECIPES / f"{id_}.json"
        if generate:
            texture = original.copy()
            for point, rgba in edits.items():
                require(mask.getpixel(point) != 0, f"{id_}: edit outside mask")
                texture.putpixel(point, rgba)
            write(texture_path, png_bytes(texture))
            write(model_path, json_text(model))
            write(recipe_path, json_text(recipe))

        check_recipe_file(recipe_path, original_recipe, recipe, row)
        require(json.loads(model_path.read_bytes()) == model, f"{id_}: wrong model")
        actual_png = texture_path.read_bytes()
        actual = open_png(actual_png)
        require(actual.tobytes() not in seen_pixels, f"Duplicate texture: {id_}")
        seen_pixels.add(actual.tobytes())
        diff, changed = compare_pixels(original, actual, mask, edits)
        cards[row["group"]].append(zhejiang.decorate(preview_card(row, original_png, actual_png, png_bytes(diff), names), row, recipe, names))
        print(f"{id_}: {changed} RGBA changes, {SIZE[0]}x{SIZE[1]}")

    verify_project_files(all_rows, locales, {row["id"] for row in all_rows} | set(extras), generate)
    template = (ROOT / "tools/preview_template.html").read_text(encoding="utf-8")
    headings = "家常素菜 家常荤菜 凉菜 汤羹 米面主食 糕点与小吃 水果茶 蛋糕卷 其他保留菜品".split()
    categories["原料与生坯"] = categories.pop("原料与生坯")
    headings = list(categories) + headings
    cards = list(categories.values()) + cards
    sections = [f'<h2>{title} · {len(group)}</h2>\n<div class="grid">\n' +
                "\n".join(group) + "\n</div>" for title, group in zip(headings, cards)]
    preview = template.replace("<!-- DISHES -->", "\n".join(sections))
    preview = preview.replace("<!-- EXTRAS -->", "\n".join(extra_cards))
    for entry in manifest["seasonings"]:
        key = entry["id"]
        plain = extra_cards[manifest["seasonings"].index(entry)]
        preview = preview.replace(plain, zhejiang.decorate(plain, {"required_mods": []}, extras[key], names))
    preview_path = ROOT / "cibi_preview.html"
    if generate:
        write(preview_path, preview)
    require(preview_path.read_bytes() == preview.encode("utf-8"), "Preview is out of sync with the PNGs")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--generate", action="store_true")
    action.add_argument("--check", action="store_true")
    parser.add_argument("fid_jar", type=Path)
    args = parser.parse_args()
    run(args.fid_jar, args.generate)
