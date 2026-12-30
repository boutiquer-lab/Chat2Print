"""색별 메시를 하나의 물체로 묶은 Bambu 3MF 를 만든다. 부품 순서가 필라멘트 번호(1부터)다."""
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


def write_project(path, meshes, center, settings):
    """center 는 물체 중심을 둘 베드 좌표, settings 는 project_settings.config 내용."""
    low = min(m.bounds[0][2] for m in meshes)
    xs = [m.bounds[i][0] for m in meshes for i in (0, 1)]
    ys = [m.bounds[i][1] for m in meshes for i in (0, 1)]
    move = (center[0] - (min(xs) + max(xs)) / 2, center[1] - (min(ys) + max(ys)) / 2, -low)
    whole = len(meshes) + 1
    objects = []
    for i, mesh in enumerate(meshes, 1):
        points = "".join(f'<vertex x="{x:.5f}" y="{y:.5f}" z="{z:.5f}"/>' for x, y, z in mesh.vertices)
        faces = "".join(f'<triangle v1="{a}" v2="{b}" v3="{c}"/>' for a, b, c in mesh.faces)
        objects.append(f'<object id="{i}" type="model"><mesh><vertices>{points}</vertices>'
                       f'<triangles>{faces}</triangles></mesh></object>')
    parts = "".join(f'<component objectid="{i}"/>' for i in range(1, whole))
    matrix = "1 0 0 0 1 0 0 0 1 " + " ".join(f"{v:.5f}" for v in move)
    model = ('<?xml version="1.0" encoding="UTF-8"?><model unit="millimeter" xml:lang="en-US" '
             'xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02" '
             'xmlns:BambuStudio="http://schemas.bambulab.com/package/2021">'
             '<metadata name="Application">BambuStudio-02.09.02.62</metadata>'
             '<metadata name="BambuStudio:3mfVersion">1</metadata><resources>' + "".join(objects)
             + f'<object id="{whole}" type="model"><components>{parts}</components></object></resources>'
             f'<build><item objectid="{whole}" transform="{matrix}" printable="1"/></build></model>')
    config = f'<?xml version="1.0" encoding="UTF-8"?><config><object id="{whole}"><metadata key="name" value="model"/><metadata key="extruder" value="1"/>'
    for i in range(1, whole):
        config += (f'<part id="{i}" subtype="normal_part"><metadata key="name" value={quoteattr(f"color {i}")}/>'
                   f'<metadata key="extruder" value="{i}"/></part>')
    config += ('</object><plate><metadata key="plater_id" value="1"/><model_instance>'
               f'<metadata key="object_id" value="{whole}"/><metadata key="instance_id" value="0"/>'
               '</model_instance></plate></config>')
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("[Content_Types].xml", TYPES)
        z.writestr("_rels/.rels", RELS)
        z.writestr("3D/3dmodel.model", model)
        z.writestr("Metadata/model_settings.config", config)
        z.writestr("Metadata/project_settings.config", json.dumps(settings))
