"""Bounded legacy model decoding, independent of proprietary client assets."""
import importlib.util
import json
from pathlib import Path
import struct
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SPEC = importlib.util.spec_from_file_location("preview_assets", Path(__file__).resolve().parents[1] / "build_preview_assets.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def fixture():
    model = bytearray(640)
    model[:4] = b"MD20"
    struct.pack_into("<I", model, 4, 264)
    struct.pack_into("<2I", model, 60, 3, 256)
    struct.pack_into("<2I", model, 80, 1, 416)
    struct.pack_into("<4I", model, 416, 1, 0, 0, 0)
    struct.pack_into("<2I", model, 128, 1, 448)
    struct.pack_into("<H", model, 448, 0)
    for index, position in enumerate(((1, 2, 3), (2, 3, 4), (3, 4, 5))):
        struct.pack_into("<3f4B4B3f2f2f", model, 256 + index * 48,
                         *position, 255, 0, 0, 0, 0, 0, 0, 0,
                         0, 0, 1, .25, .75, 0, 0)
    skin = bytearray(256)
    skin[:4] = b"SKIN"
    struct.pack_into("<2I", skin, 4, 3, 48)
    struct.pack_into("<3H", skin, 48, 2, 0, 1)
    struct.pack_into("<2I", skin, 12, 3, 56)
    struct.pack_into("<3H", skin, 56, 0, 1, 2)
    struct.pack_into("<2I", skin, 28, 1, 80)
    struct.pack_into("<10H", skin, 80, 201, 0, 0, 3, 0, 3, 1, 0, 1, 0)
    struct.pack_into("<2I", skin, 36, 1, 144)
    struct.pack_into("<2B11H", skin, 144, 0, 0, 0, 0, 0, 65535, 0, 0, 1, 0, 0, 0, 0)
    return model, skin


class LegacyGeometryTests(unittest.TestCase):
    def test_coordinate_normal_uv_and_skin_vertex_indirection(self):
        model, skin = fixture()
        decoded = MODULE.geometry(model, skin)
        self.assertEqual(decoded["positions"][:3], [-2.0, 3.0, 1.0])
        self.assertEqual(decoded["normals"][:3], [-0.0, 1.0, 0.0])
        self.assertEqual(decoded["uvs"][:2], [.25, .75])
        self.assertEqual(decoded["parts"], [{"geoset": 201, "material": 0, "indices": [2, 0, 1]}])
        self.assertEqual(decoded["textures"], [{"kind": 1, "name": ""}])

    def test_only_legacy_m2_and_skin_are_admitted(self):
        for kind in ("version", "m2", "skin"):
            with self.subTest(kind=kind):
                model, skin = fixture()
                if kind == "version": struct.pack_into("<I", model, 4, 999)
                elif kind == "m2": model[:4] = b"MD21"
                else: skin[:4] = b"BAD!"
                with self.assertRaises(ValueError): MODULE.geometry(model, skin)

    def test_unbounded_or_out_of_file_arrays_fail(self):
        for count, offset in ((1000001, 256), (3, 630), (0xFFFFFFFF, 0)):
            with self.subTest(count=count, offset=offset):
                model, skin = fixture()
                struct.pack_into("<2I", model, 60, count, offset)
                with self.assertRaises(ValueError): MODULE.geometry(model, skin)

    def test_invalid_indices_triangles_and_nonfinite_vertices_fail(self):
        for kind in ("vertex", "lookup", "triangle", "nan"):
            with self.subTest(kind=kind):
                model, skin = fixture()
                if kind == "vertex": struct.pack_into("<H", skin, 48, 99)
                elif kind == "lookup": struct.pack_into("<H", skin, 56, 99)
                elif kind == "triangle": struct.pack_into("<H", skin, 80 + 10, 2)
                else: struct.pack_into("<f", model, 256, float("nan"))
                with self.assertRaises(ValueError): MODULE.geometry(model, skin)


class PaletteAlphaTests(unittest.TestCase):
    @staticmethod
    def image(depth, alpha, blp1=False):
        palette_offset = 156 if blp1 else 148
        offset = palette_offset + 1024
        data = bytearray(offset + 4 + len(alpha))
        data[:4] = b"BLP1" if blp1 else b"BLP2"
        struct.pack_into("<I", data, 4, 1)
        if blp1:
            struct.pack_into("<I", data, 8, depth)
        else:
            data[8:12] = bytes((1, depth, 8, 1))
        struct.pack_into("<2I", data, 12, 4, 1)
        struct.pack_into("<I", data, 28 if blp1 else 20, offset)
        struct.pack_into("<I", data, 92 if blp1 else 84, 4 + len(alpha))
        # Palette fourth bytes intentionally zero: they are not the alpha plane.
        data[palette_offset:palette_offset + 8] = bytes((20, 40, 80, 0, 30, 60, 120, 0))
        data[offset:offset + 4] = bytes((0, 1, 0, 1))
        data[offset + 4:] = alpha
        return MODULE.decode_blp(bytes(data))

    def test_no_alpha_plane_means_opaque_palette_colors(self):
        for blp1 in (False, True):
            with self.subTest(blp1=blp1):
                image = self.image(0, b"", blp1)
                self.assertEqual(list(image.getdata()), [(80, 40, 20, 255), (120, 60, 30, 255)] * 2)

    def test_eight_bit_alpha_uses_mip_plane(self):
        for blp1 in (False, True):
            with self.subTest(blp1=blp1):
                self.assertEqual(list(self.image(8, bytes((0, 64, 128, 255)), blp1).getchannel("A").getdata()), [0, 64, 128, 255])

    def test_four_bit_alpha_uses_low_nibble_first(self):
        for blp1 in (False, True):
            with self.subTest(blp1=blp1):
                self.assertEqual(list(self.image(4, bytes((0xF0, 0x78)), blp1).getchannel("A").getdata()), [0, 255, 136, 119])

    def test_one_bit_alpha_uses_low_bit_first(self):
        for blp1 in (False, True):
            with self.subTest(blp1=blp1):
                self.assertEqual(list(self.image(1, bytes((0b1010,)), blp1).getchannel("A").getdata()), [0, 255, 0, 255])


class FullEquipmentPreviewTests(unittest.TestCase):
    def test_raw_member_cache_is_bounded_lru_and_missing_names_are_reused(self):
        class Archive:
            def __init__(self):
                self.calls = []

            def read_file(self, name):
                self.calls.append(name.lower())
                return None if name.lower() == "missing" else name.lower().encode() * 2

        with tempfile.TemporaryDirectory() as root, patch.dict("sys.modules", {"mpyq": SimpleNamespace(MPQArchive=None)}):
            client = MODULE.Client(Path(root))
        client.MAX_CACHE_BYTES = 4
        archive = Archive()
        client.archives = [archive]
        self.assertEqual(client.read("A"), b"aa")
        self.assertEqual(client.read("B"), b"bb")
        self.assertEqual(client.read("a"), b"aa")
        self.assertEqual(client.read("C"), b"cc")
        self.assertEqual(list(client.cache), ["a", "c"])
        self.assertEqual(client.cache_bytes, 4)
        self.assertEqual(archive.calls.count("a"), 1)
        self.assertEqual(client.read("large"), b"largelarge")
        self.assertNotIn("large", client.cache)
        self.assertEqual(client.cache_bytes, 4)
        for name in ("missing", "MISSING"):
            with self.assertRaises(FileNotFoundError):
                client.read(name)
        self.assertEqual(archive.calls.count("missing"), 1)
        for name in ("../secret", "C:/secret", "\\secret", ""):
            with self.assertRaises(ValueError):
                client.read(name)

    def test_equipment_only_adds_full_metadata_and_preserves_existing_models(self):
        from PIL import Image

        def row(identity):
            values = [0] * 23
            values[0], values[7:10], values[15], values[16] = identity, [1, 2, 3], 1, 2
            if identity == 400:
                values[15] = 3
            return tuple(values)

        def fake_dbc(path):
            if path.name == "ItemDisplayInfo.dbc":
                return [row(identity) for identity in range(1, 401)], lambda offset: {0: "", 1: "cloth", 2: "absent", 3: "bad"}[offset]
            return [], lambda _offset: ""

        class ArchiveClient:
            def __init__(self, _directory):
                self.reads = []

            def read(self, name):
                self.reads.append(name)
                if "bad_M.blp" in name:
                    raise RuntimeError("Unsupported compression type.")
                if "cloth_U.blp" in name or "bad_U.blp" in name:
                    return b"fixture BLP"
                raise FileNotFoundError(name)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            output = root / "preview"
            (output / "models").mkdir(parents=True)
            mesh = output / "models/1_0.json"
            mesh.write_bytes(b"previous private model bytes")
            original = {"schema_version": 1, "format": "wow335-native-static", "client_build": 12340,
                        "variants": {"1_0": {"mesh": "models/1_0.json", "sections": [], "retained": "unchanged"}},
                        "equipment": {"old": {}}, "asset_revision": "old"}
            (output / "manifest.json").write_text(json.dumps(original), encoding="utf-8")
            catalog = root / "catalog.json"
            # More entries than the old whole-catalog bound, plus a declared
            # missing display that must be reported without losing other gear.
            catalog.write_text(json.dumps({"schema_version": 1, "client_build": 12340,
                                           "equipment": [{"display_id": i} for i in range(1, 401)] + [{"display_id": 999}]}), encoding="utf-8")
            with patch.object(MODULE, "Client", ArchiveClient), patch.object(MODULE, "dbc", side_effect=fake_dbc), \
                    patch.object(MODULE, "decode_blp", return_value=Image.new("RGBA", (2, 2), (20, 30, 40, 255))):
                result = MODULE.build(root, output, [1], catalog, equipment_only=True)
            self.assertEqual(mesh.read_bytes(), b"previous private model bytes")
            self.assertEqual(result["variants"], original["variants"])
            self.assertEqual(len(result["equipment"]), 400)
            self.assertNotIn("old", result["equipment"])
            self.assertEqual(result["equipment_requested_displays"], 401)
            self.assertEqual(result["equipment_missing_display_ids"], [999])
            self.assertEqual(result["missing_equipment_layer_count"], 800)
            gear = result["equipment"]["400"]
            self.assertEqual(gear["geoset_groups"], [1, 2, 3])
            self.assertEqual(gear["missing_layers"], {"0": [1], "1": [1]})
            for layers in gear["layers"].values():
                self.assertIsNotNone(layers[0])
                self.assertTrue((output / layers[0]).is_file())
                self.assertIsNone(layers[1])
            self.assertEqual(result["equipment_supported"], "body-textures-only")
            self.assertRegex(result["equipment_catalog_sha256"], r"^[a-f0-9]{64}$")
            self.assertRegex(result["asset_revision"], r"^[a-f0-9]{64}$")
            self.assertFalse((output / "manifest.json.tmp").exists())
            self.assertEqual(json.loads((output / "manifest.json").read_text()), result)

    def test_revision_covers_metadata_changes_when_texture_bytes_are_reused(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "unchanged.png").write_bytes(b"same texture bytes")
            manifest = {"equipment": {"1": {"geoset_groups": [1, 2, 3]}}}
            first = MODULE.asset_revision(root, manifest)
            self.assertEqual(first, MODULE.asset_revision(root, {**manifest, "asset_revision": "ignored"}))
            manifest["equipment"]["1"]["geoset_groups"] = [2, 2, 3]
            self.assertNotEqual(first, MODULE.asset_revision(root, manifest))
            # A manifest itself and a leftover temporary publication are not
            # recursive inputs to the identity of their own assets.
            before = MODULE.asset_revision(root, manifest)
            (root / "manifest.json").write_text("old metadata")
            (root / "manifest.json.tmp").write_text("interrupted metadata")
            self.assertEqual(before, MODULE.asset_revision(root, manifest))

if __name__ == "__main__":
    unittest.main()
