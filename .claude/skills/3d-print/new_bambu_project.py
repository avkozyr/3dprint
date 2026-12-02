import json
import math
import re
import sys
import uuid
import zipfile
from pathlib import Path

from build_bambu_project import bounds, read_plate_file

PRESETS = Path.home() / "Library/Application Support/BambuStudio/system/BBL/filament"
BED = 180
PLATE_STRIDE = BED * 1.2
NAME = re.compile(r'<object id="\d+"[^>]*name="([^"]*)"[^>]*>\s*<mesh>')
MODEL_OPEN = (
    '<?xml version="1.0" encoding="UTF-8"?>\n'
    '<model unit="millimeter" xml:lang="en-US"'
    ' xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02"'
    ' xmlns:BambuStudio="http://schemas.bambulab.com/package/2021"'
    ' xmlns:p="http://schemas.microsoft.com/3dmanufacturing/production/2015/06"'
    ' requiredextensions="p">\n'
    ' <metadata name="Application">{application}</metadata>\n'
    ' <metadata name="BambuStudio:3mfVersion">1</metadata>\n'
)
APPLICATION = re.compile(r'<metadata name="Application">([^<]*)</metadata>')
MODEL_REL = "http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"


def preset_files():
    return {path.stem: path for path in PRESETS.rglob("*.json")}


def resolve_preset(name, files):
    if name not in files:
        raise SystemExit(f"Filament preset not found in Bambu Studio: {name}")
    data = json.loads(files[name].read_text())
    parent = data.get("inherits")
    merged = resolve_preset(parent, files) if parent else {}
    merged.update(data)
    return merged


def filament_settings(template, presets, colours):
    slots = len(template["filament_settings_id"])
    count = len(presets)
    settings = dict(template)
    for key, value in template.items():
        if not isinstance(value, list) or not value or len(value) % slots:
            continue
        if not key.startswith(("filament", "nozzle_temperature")) and not all(key in p for p in presets):
            continue
        chunk = len(value) // slots
        merged = []
        for index, preset in enumerate(presets):
            base = min(index, slots - 1) * chunk
            own = preset.get(key)
            if isinstance(own, list) and len(own) >= chunk:
                merged += [str(item) for item in own[:chunk]]
            else:
                merged += value[base:base + chunk]
        settings[key] = merged
    settings["filament_settings_id"] = [p["name"] for p in presets]
    settings["filament_ids"] = [p.get("filament_id", "") for p in presets]
    settings["filament_colour"] = list(colours)
    settings["filament_multi_colour"] = list(colours)
    settings["filament_self_index"] = [str(i + 1) for i in range(count)]
    settings["flush_volumes_matrix"] = ["0" if a == b else "300" for a in range(count) for b in range(count)]
    settings["flush_volumes_vector"] = ["140"] * (2 * count)
    return settings


def part_names(path):
    with zipfile.ZipFile(path) as archive:
        return NAME.findall(archive.read("3D/3dmodel.model").decode())


def centred(vertices):
    low, high = bounds(vertices)
    centre = tuple((a + b) / 2 for a, b in zip(low, high))
    return centre, [tuple(v - c for v, c in zip(vertex, centre)) for vertex in vertices]


def mesh_xml(part_id, vertices, triangles):
    lines = [f'  <object id="{part_id}" p:UUID="{uuid.uuid4()}" type="model">', "   <mesh>", "    <vertices>"]
    lines += [f'     <vertex x="{x:.9g}" y="{y:.9g}" z="{z:.9g}"/>' for x, y, z in vertices]
    lines += ["    </vertices>", "    <triangles>"]
    lines += [f'     <triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in triangles]
    lines += ["    </triangles>", "   </mesh>", "  </object>"]
    return "\n".join(lines)


def translation(offset):
    return "1 0 0 0 1 0 0 0 1 " + " ".join(f"{value:.9g}" for value in offset)


def matrix(offset):
    x, y, z = (f"{value:.9g}" for value in offset)
    return f"1 0 0 {x} 0 1 0 {y} 0 0 1 {z} 0 0 0 1"


def plate_origin(index, count):
    columns = math.ceil(math.sqrt(count))
    return (BED / 2 + (index % columns) * PLATE_STRIDE, BED / 2 - (index // columns) * PLATE_STRIDE, 0)


def build(model_dir, template_path, output_path):
    layout = json.loads((model_dir / "layout.json").read_text())
    with zipfile.ZipFile(template_path) as template:
        settings = json.loads(template.read("Metadata/project_settings.config"))
        static = {name: template.read(name) for name in ("[Content_Types].xml", "Metadata/slice_info.config")}
        application = APPLICATION.search(template.read("3D/3dmodel.model").decode()).group(1)
    model_open = MODEL_OPEN.format(application=application)
    if settings["printer_settings_id"] != layout["printer"]:
        raise SystemExit(f'Template printer {settings["printer_settings_id"]} is not {layout["printer"]}')

    plate_files = list(layout["plates"])
    files = preset_files()
    presets = [resolve_preset(layout["filaments"][name]["preset"], files) for name in plate_files]
    for name, preset in zip(plate_files, presets):
        preset["name"] = layout["filaments"][name]["preset"]
    colours = [layout["filaments"][name]["hex"] for name in plate_files]
    settings = filament_settings(settings, presets, colours)
    embedded = {}
    process = layout.get("process")
    if process:
        parent = settings["print_settings_id"]
        name = f'{parent} - {layout["design"]}'
        own = {"from": "project", "inherits": parent, "name": name, "print_settings_id": name, "version": settings["version"]}
        own.update({key: settings[key] for key in ("print_extruder_id", "print_extruder_variant")})
        own.update(process)
        embedded["Metadata/process_settings_1.config"] = json.dumps(own, indent=4)
        settings.update(process)
        settings["print_settings_id"] = name
        settings["inherits_group"] = [parent] + [""] * (len(plate_files) + 1)
        settings["different_settings_to_system"] = [";".join(process)] + [""] * (len(plate_files) + 1)

    next_id = 1
    object_files = {}
    resources, items, objects, plates, assemble, cuts = [], [], [], [], [], []
    for index, plate_file in enumerate(plate_files):
        meshes = read_plate_file(model_dir / plate_file)
        names = part_names(model_dir / plate_file)
        object_path = f"3D/Objects/object_{index + 1}.model"
        parts, components, meshes_xml, volumes = [], [], [], []
        for volume, (vertices, triangles) in enumerate(meshes):
            centre, local = centred(vertices)
            part_id = next_id
            next_id += 1
            meshes_xml.append(mesh_xml(part_id, local, triangles))
            components.append(
                f'    <component p:path="/{object_path}" objectid="{part_id}" p:UUID="{uuid.uuid4()}"'
                f' transform="{translation(centre)}"/>'
            )
            name = names[volume] if volume < len(names) else f"part {volume + 1}"
            parts.append(
                f'    <part id="{part_id}" subtype="normal_part" uuid="{uuid.uuid4()}">\n'
                f'      <metadata key="name" value="{name}"/>\n'
                f'      <metadata key="matrix" value="{matrix(centre)}"/>\n'
                f'      <metadata key="source_file" value="{plate_file}"/>\n'
                f'      <metadata key="source_object_id" value="0"/>\n'
                f'      <metadata key="source_volume_id" value="{volume}"/>\n'
                f'      <metadata key="source_offset_x" value="{centre[0]:.9g}"/>\n'
                f'      <metadata key="source_offset_y" value="{centre[1]:.9g}"/>\n'
                f'      <metadata key="source_offset_z" value="{centre[2]:.9g}"/>\n'
                f'      <mesh_stat face_count="{len(triangles)}" edges_fixed="0" degenerate_facets="0"'
                f' facets_removed="0" facets_reversed="0" backwards_edges="0"/>\n'
                f"    </part>"
            )
            volumes.append(f'   <assemble_item object_id="{{object}}" volume_id="{volume}" transform="{translation(centre)}" />')
        object_id = next_id
        next_id += 1
        origin = plate_origin(index, len(plate_files))
        object_files[object_path] = model_open +" <resources>\n" + "\n".join(meshes_xml) + "\n </resources>\n <build/>\n</model>\n"
        resources.append(
            f'  <object id="{object_id}" p:UUID="{uuid.uuid4()}" type="model">\n   <components>\n'
            + "\n".join(components) + "\n   </components>\n  </object>"
        )
        items.append(f'  <item objectid="{object_id}" p:UUID="{uuid.uuid4()}" transform="{translation(origin)}" printable="1"/>')
        faces = sum(len(triangles) for _, triangles in meshes)
        overrides = "".join(
            f'    <metadata key="{key}" value="{value}"/>\n'
            for key, value in layout.get("object_settings", {}).get(plate_file, {}).items()
        )
        objects.append(
            f'  <object id="{object_id}">\n'
            f'    <metadata key="name" value="{Path(plate_file).stem}"/>\n'
            f'    <metadata key="extruder" value="{index + 1}"/>\n'
            + overrides
            + f'    <metadata face_count="{faces}"/>\n' + "\n".join(parts) + "\n  </object>"
        )
        plates.append(
            "  <plate>\n"
            f'    <metadata key="plater_id" value="{index + 1}"/>\n'
            '    <metadata key="plater_name" value=""/>\n'
            '    <metadata key="locked" value="false"/>\n'
            '    <metadata key="filament_map_mode" value="Auto For Flush"/>\n'
            f'    <metadata key="filament_maps" value="{" ".join(["1"] * len(plate_files))}"/>\n'
            f'    <metadata key="filament_volume_maps" value="{" ".join(["0"] * len(plate_files))}"/>\n'
            "    <model_instance>\n"
            f'      <metadata key="object_id" value="{object_id}"/>\n'
            '      <metadata key="instance_id" value="0"/>\n'
            f'      <metadata key="identify_id" value="{100 + index}"/>\n'
            "    </model_instance>\n  </plate>"
        )
        assemble.append(f'   <assemble_item object_id="{object_id}" instance_id="0" transform="{translation(origin)}" offset="0 0 0" />')
        assemble += [line.format(object=object_id) for line in volumes]
        cuts.append(f' <object id="{index + 1}">\n  <cut_id id="0" check_sum="1" connectors_cnt="0"/>\n </object>')
        print(f"plate {index + 1}: {plate_file}, {len(meshes)} parts, {faces} faces, filament {settings['filament_settings_id'][index]} {colours[index]}")

    relations = "\n".join(
        f' <Relationship Target="/{path}" Id="rel-{number + 1}" Type="{MODEL_REL}"/>' for number, path in enumerate(object_files)
    )
    package = '<?xml version="1.0" encoding="UTF-8"?>\n<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">\n{}\n</Relationships>\n'
    with zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, data in static.items():
            archive.writestr(name, data)
        archive.writestr("_rels/.rels", package.format(f' <Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="{MODEL_REL}"/>'))
        archive.writestr("3D/_rels/3dmodel.model.rels", package.format(relations))
        archive.writestr(
            "3D/3dmodel.model",
            model_open + " <resources>\n" + "\n".join(resources) + "\n </resources>\n <build>\n" + "\n".join(items) + "\n </build>\n</model>\n",
        )
        for path, text in object_files.items():
            archive.writestr(path, text)
        archive.writestr(
            "Metadata/model_settings.config",
            '<?xml version="1.0" encoding="UTF-8"?>\n<config>\n' + "\n".join(objects + plates)
            + "\n  <assemble>\n" + "\n".join(assemble) + "\n  </assemble>\n</config>\n",
        )
        archive.writestr("Metadata/project_settings.config", json.dumps(settings, indent=4))
        for name, text in embedded.items():
            archive.writestr(name, text)
        archive.writestr("Metadata/cut_information.xml", '<?xml version="1.0" encoding="utf-8"?>\n<objects>\n' + "\n".join(cuts) + "\n</objects>\n")
        archive.writestr(
            "Metadata/filament_sequence.json",
            json.dumps({f"plate_{i + 1}": {"nozzle_sequence": [], "optimal_assignment": [], "sequence": []} for i in range(len(plate_files))}),
        )
    print(f"PROJECT WRITTEN: {output_path}")


if __name__ == "__main__":
    build(Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]))
