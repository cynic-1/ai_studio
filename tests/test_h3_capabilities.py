import unittest
from unittest import mock

from pydantic import ValidationError

import comfyui_client as cc
import h3_capabilities as h3
import prompt_enhancer
from backend.schemas import VideoGenerateInput


class H3CapabilityContractTests(unittest.TestCase):
    def test_mode_inference_covers_last_frame_and_reference_audio(self):
        self.assertEqual(h3.infer_mode(), "t2v")
        self.assertEqual(h3.infer_mode(first_frame=True), "i2v")
        self.assertEqual(h3.infer_mode(first_frame=True, ref_images=1), "i2v_ref")
        self.assertEqual(h3.infer_mode(last_frame=True), "l2v")
        self.assertEqual(h3.infer_mode(first_frame=True, last_frame=True), "fl2v")
        self.assertEqual(h3.infer_mode(first_frame=True, last_frame=True, ref_images=1), "fl2v_ref")
        self.assertEqual(h3.infer_mode(ref_images=1, ref_audios=1), "r2v")

    def test_official_duration_and_reference_rules_are_executable(self):
        self.assertTrue(h3.validate_request(mode="t2v", duration=4)["valid"])
        self.assertFalse(h3.validate_request(mode="t2v", duration=3.9)["valid"])
        audio_only = h3.validate_request(mode="r2v", duration=5, ref_audios=1)
        self.assertFalse(audio_only["valid"])
        self.assertIn("audio_only_reference", [item["code"] for item in audio_only["errors"]])
        mixed = h3.validate_request(
            mode="r2v", duration=5, first_frame=True, ref_images=1)
        self.assertFalse(mixed["valid"])
        self.assertIn("mixed_input_modes", [item["code"] for item in mixed["errors"]])
        hybrid = h3.validate_request(
            mode="i2v_ref", duration=5, first_frame=True, ref_images=1)
        self.assertTrue(hybrid["valid"], hybrid)
        hybrid_audio = h3.validate_request(
            mode="i2v_ref", duration=5, first_frame=True, ref_images=1, ref_audios=1)
        self.assertFalse(hybrid_audio["valid"])
        self.assertIn("hybrid_images_only", [item["code"] for item in hybrid_audio["errors"]])

    def test_l2va_fallback_has_final_frame_alignment_and_valid_structure(self):
        result = prompt_enhancer.enhance(
            "l2v", "玻璃杯落地碎裂，最后停在参考图构图。", duration=4, use_llm=False)
        self.assertTrue(result["validation"]["valid"], result["validation"])
        self.assertIn("4.00-second mark", result["enhanced"].splitlines()[0])
        self.assertEqual(result["contract_version"], h3.CONTRACT_VERSION)

    def test_r2v_graph_wires_standalone_audio_and_never_silently_truncates(self):
        with mock.patch.object(cc, "h3_config", return_value={}):
            graph = cc.build_r2v_graph(
                "prompt", 864, 480, 5, 42, 10,
                ref_images=["character.png"],
                ref_audios=[{"file": "voice.wav"}],
            )
            self.assertEqual(graph["91"]["class_type"], "LoadAudio")
            self.assertEqual(graph["20"]["inputs"]["ref_audios.ref_audio_0"], ["91", 0])
            with self.assertRaisesRegex(ValueError, "参考图片最多 9"):
                cc.build_r2v_graph(
                    "prompt", 864, 480, 5, 42, 10,
                    ref_images=[f"p{i}.png" for i in range(10)],
                )

    def test_i2v_reference_hybrid_wires_refs_into_fl2va_node(self):
        with mock.patch.object(cc, "h3_config", return_value={}):
            graph = cc.build_t2v_graph(
                "prompt", 1152, 640, 5, 42, 12,
                first_frame="first.png", reference_images=["identity.png"],
            )
            self.assertEqual(graph["20"]["class_type"], "MiniMaxH3ImageToVideo")
            self.assertEqual(graph["20"]["inputs"]["first_frame"], ["5", 0])
            self.assertEqual(graph["20"]["inputs"]["ref_images.ref_image_0"], ["41", 0])

    def test_schema_accepts_four_seconds_and_rejects_invalid_mode_inputs(self):
        valid = VideoGenerateInput(prompt="test", duration=4)
        self.assertEqual(valid.duration, 4)
        hybrid = VideoGenerateInput(
            mode="i2v_ref", prompt="test", duration=4, first_frame="first.png",
            ref_images=["identity.png"],
        )
        self.assertEqual(hybrid.mode, "i2v_ref")
        with self.assertRaises(ValidationError):
            VideoGenerateInput(mode="l2v", prompt="test", duration=4)
        with self.assertRaises(ValidationError):
            VideoGenerateInput(
                mode="r2v", prompt="test", duration=5,
                ref_audios=[{"file": "audio.wav"}],
            )


if __name__ == "__main__":
    unittest.main()
