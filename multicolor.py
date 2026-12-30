"""물체마다 색별 메시를 묶은 Bambu 3MF 를 만든다. 물체를 따로 두어야 출력 중에 하나만 취소할 수 있다."""
import json
import zipfile
from xml.sax.saxutils import quoteattr

TYPES = """<?xml version="1.0" encoding="UTF-8"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
<Default Extension="model" ContentType="application/vnd.ms-package.3dmanufacturing-3dmodel+xml"/></Types>"""
RELS = """<?xml version="1.0" encoding="UTF-8"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
<Relationship Target="/3D/3dmodel.model" Id="rel-1" Type="http://schemas.microsoft.com/3dmanufacturing/2013/01/3dmodel"/></Relationships>"""


def write_project(path, objects, move, settings):
    """objects 는 물체마다 [(필라멘트 번호, 메시)], move 는 모두에게 더할 이동(x, y, z), settings 는 project_settings.config 내용.
    물체 이름은 1부터의 번호이고, 슬라이싱 결과에서 프린터가 쓰는 번호(identify_id)를 찾는 데 쓴다."""
    resources, build, config, instances, number = [], "", "", "", 0
    matrix = "1 0 0 0 1 0 0 0 1 " + " ".join(f"{v:.5f}" for v in move)
    for name, parts in enumerate(objects, 1):
        components = settings_of_parts = ""
        for extruder, mesh in parts:
            number += 1
            points = "".join(f'<vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>' for x, y, z in mesh.vertices)
            faces = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in mesh.faces)
            resources.append(f'<object id="{number}" type="model"><mesh><vertices>{points}</vertices>'
                             f'<triangles>{faces}</triangles></mesh></object>')
            components += f'<component objectid="{number}"/>'
            settings_of_parts += (f'<part id="{number}" subtype="normal_part"><metadata key="name" value={quoteattr(f"color {extruder}")}/>'
                                  f'<metadata key="extruder" value="{extruder}"/></part>')
        number += 1
        resources.append(f'<object id="{number}" type="model"><components>{components}</components></object>')
        build += f'<item objectid="{number}" transform="{matrix}" printable="1"/>'
        config += (f'<object id="{number}"><metadata key="name" value="{name}"/><metadata key="extruder" value="{parts[0][0]}"/>'
                   f'{settings_of_parts}</object>')
        instances += (f'<model_instance><metadata key="object_id" value="{number}"/><metadata key="instance_id" value="0"/>'
                      '</model_instance>')
    model = ('<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xml:lang="en-US" '
             'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
             'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021">'
             '<metadata name="Application">BambuStudio-02.09.02.62</metadata>'
             '<metadata name="BambuStudio:3mfVersion">1</metadata><resources>' + "".join(resources)
             + f'</resources><build>{build}</build></model>')
    config = ('<?xml version="1.0" encoding="UTF-8"?><config>' + config
              + f'<plate><metadata key="plater_id" value="1"/>{instances}</plate></config>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", TYPES)
        z.writestr("_rels/.rels", RELS)
        z.writestr("3D/3dmodel.model", model)
        z.writestr("Metadata/model_settings.config", config)
        z.writestr("Metadata/project_settings.config", json.dumps(settings))
