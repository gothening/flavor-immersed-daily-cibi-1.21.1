"""Regional recipes and steam-box inputs. Resolve optional dependencies before registration."""
import html
import json
from pathlib import Path
from zipfile import ZipFile
from PIL import Image

FID = "flavor_immersed_daily"
MOD = FID + "_cibi"
LABELS = {FID + "_" + k: v for k, v in (
    ("argo", "FIDA"), ("mari", "Mari"), ("potus", "Potus"), ("fruit", "Fruit"))}
DEVICES = dict(craft="无序合成", bake="熔炉", pot="锅", wok="炒锅", dryer="烘干机",
               jar="腌制缸", fryingpan="油炸锅", mortar="研钵", steambox="蒸箱", pressurecooker="高压锅", teapot="茶壶")
TIMES = dict(steambox=200, jar=40, dryer=160, mortar=0, wok=0, pot=120, fryingpan=60)


def make_recipe(row):
    device = row["device"]
    inputs = [{"item": k} for k in row["inputs"]]
    result = {"id": MOD + ":" + row["id"], "count": 1}
    if device == "bake":
        recipe = dict(type="minecraft:smelting", ingredient=inputs[0], result=result,
                      cookingtime=200, experience=0.1, category="food")
    elif device == "craft":
        recipe = dict(type="minecraft:crafting_shapeless", ingredients=inputs, result=result)
    else:
        recipe = dict(type="fidworkblock:cooking", ingredients=inputs, result=result,
                      appliance=device, cookingTime=TIMES[device])
    if row["required_mods"]:
        recipe["neoforge:conditions"] = [{"type": "neoforge:mod_loaded", "modid": mod}
                                         for mod in row["required_mods"]]
    return recipe


def decorate(card, row, recipe, names):
    mods = row["required_mods"]
    label = "本体独立内容"
    if mods:
        label = LABELS[mods[0]] + " 联动" if len(mods) == 1 else "多附属联合联动 · 需同时安装 " + " + ".join(LABELS[m] for m in mods)
    device = recipe.get("appliance", "bake" if "ingredient" in recipe else "craft")
    inputs = recipe.get("ingredients") or [recipe["ingredient"]]
    def name(slot):
        item = slot["item"]
        return html.escape(names.get("item." + item.replace(":", "."), item))
    text = " + ".join(map(name, inputs))
    output = recipe["result"]
    details = (f'<code>{output["id"]}</code><p>{label}</p>'
               f'<p>{DEVICES[device]} · {text} → ×{output.get("count", 1)}</p>')
    return card.replace("<article>", f'<article data-mods="{" ".join(mods)}">').replace("</article>", details + "</article>")


def expand(api, fid_path, base, names, upstream, tags, generate):
    rows = json.loads((api.ROOT / "tools/zhejiang.json").read_bytes())
    labels = {"minecraft:oak_leaves": "橡树树叶", "minecraft:sugar": "糖"}
    sources = {}
    models = set()
    archives = list(fid_path.parent.glob("*flavor_immersed_daily_*.jar"))
    archives += list((api.ROOT.parent / "Flavor Immersed Daily Fruit 1.21.1").glob("*.jar"))
    for path in archives:
        if MOD in path.name:
            continue
        with ZipFile(path) as archive:
            for mod in LABELS:
                prefix = "assets/" + mod + "/"
                lang = prefix + "lang/zh_cn.json"
                if lang not in archive.namelist():
                    continue
                names.update(json.loads(archive.read(lang)))
                models.update(mod + ":" + x.split("/")[-1][:-5] for x in archive.namelist()
                              if x.startswith(prefix + "models/item/") and x.endswith(".json"))
                for row in rows:
                    source = row.get("source", "")
                    if source.startswith(mod + ":"):
                        sources[source] = archive.read(prefix + "textures/item/" + source.split(":")[1] + ".png")
                if mod.endswith("_fruit"):
                    recipes, more = api.load_recipe_data([archive])
                    upstream.update(recipes)
                    for key, members in more.items():
                        tags.setdefault(key, []).extend(members)
    names.update({"item." + k.replace(":", "."): v for k, v in labels.items()})
    requirements = {}
    sections = {}
    def save(path, data):
        if generate:
            api.write(path, data)
        api.require(path.read_bytes() == data, str(path))
    for row in rows:
        key = row["id"]
        item = MOD + ":" + key
        needed = set(row.get("required_mods", []))
        for ingredient in row["inputs"]:
            ns = ingredient.split(":")[0]
            if ns == MOD:
                needed.update(requirements[ingredient])
            elif ns in LABELS:
                api.require(ingredient in models, ingredient)
                needed.add(ns)
            elif ns == FID:
                api.verify_item(base, ingredient)
            else:
                api.require(ingredient in labels or ingredient == "minecraft:egg", ingredient)
        api.require(item not in requirements and needed <= LABELS.keys(), key)
        row["required_mods"] = requirements[item] = sorted(needed)
        names["item." + MOD + "." + key] = row["zh_cn"]
        recipe = make_recipe(row)
        if row["device"] in ("bake", "steambox", "dryer", "mortar", "fryingpan"):
            api.require(len(row["inputs"]) == 1, key)
        if "ingredients" in recipe:
            api.verify_input_conflicts(recipe, upstream, tags)
        else:
            for other in upstream.values():
                if other["type"] == recipe["type"]:
                    api.require(not api.ingredients_match(other.get("ingredient"), row["inputs"][0], tags), key)
        upstream[item] = recipe
        save(api.RECIPES / (key + ".json"), api.json_text(recipe).encode())
        model = {"parent": "minecraft:item/generated", "textures": {"layer0": MOD + ":item/" + key}}
        save(api.ASSETS / "models/item" / (key + ".json"), api.json_text(model).encode())
        figures = ""
        if "patch" in row:
            source = row["source"]
            original = sources.get(source) or base.read(api.fid_asset("textures/item/" + source.split(":")[1] + ".png"))
            image = api.open_png(original)
            mask = Image.new("1", (16, 16))
            edits = {}
            for index, rgba in row["patch"].items():
                point = int(index) % 16, int(index) // 16
                mask.putpixel(point, 255)
                edits[point] = tuple(bytes.fromhex(rgba))
            save(api.MASKS / (key + ".png"), api.png_bytes(mask))
            before = image.copy()
            for point, color in edits.items():
                image.putpixel(point, color)
            diff, _ = api.compare_pixels(before, image, mask, edits)
            figures = api.content_image(original, "原型 · " + names.get("item." + source.replace(":", "."), source))
        else:
            image = Image.frombytes("RGBA", (16, 16), bytes.fromhex("".join(row["pixels"])))
        data = api.png_bytes(image)
        save(api.ASSETS / "textures/item" / (key + ".png"), data)
        figures += api.content_image(data, "成品")
        if "patch" in row:
            figures += api.content_image(api.png_bytes(diff), "像素差异")
        card = f'<article><h2>{row["zh_cn"]}</h2><div class="images">{figures}</div></article>'
        sections.setdefault(row["category"], []).append(decorate(card, row, recipe, names))
    return rows, sections
