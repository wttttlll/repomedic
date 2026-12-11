"""Skill discovery, matching and lazy loading; no network or LLM needed."""
import tempfile
import unittest
from pathlib import Path

from skills.skill_loader import SkillLoader, format_skill_context


class SkillLoaderTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.skills = Path(temp.name) / "skills"
        folder = self.skills / "repo-debug"
        folder.mkdir(parents=True)
        self.file = folder / "SKILL.md"
        self.file.write_text(
            "---\nname: repo-debug\n"
            "description: Analyze and fix Python code bugs.\n---\n"
            "# Debug workflow\nRead files, run tests, and verify.\n",
            encoding="utf-8",
        )
        self.loader = SkillLoader(self.skills)

    def test_discover_reads_metadata(self):
        infos = self.loader.discover()
        self.assertEqual(len(infos), 1)
        self.assertEqual(infos[0].name, "repo-debug")
        self.assertIn("Python code", infos[0].description)

    def test_explicit_load_by_name(self):
        skill = self.loader.load_by_name("repo-debug")
        self.assertEqual(skill.name, "repo-debug")
        self.assertIn("run tests", skill.instructions)

    def test_catalog_only_advertises_allowlisted_skill(self):
        other = self.skills / "other-skill"
        other.mkdir()
        (other / "SKILL.md").write_text(
            "---\nname: other-skill\ndescription: Unrelated\n---\nHello\n",
            encoding="utf-8",
        )
        loader = SkillLoader(
            self.skills,
            allowlist=frozenset({"repo-debug"}),
        )
        catalog = loader.format_skill_catalog()
        self.assertIn("repo-debug", catalog)
        self.assertNotIn("other-skill", catalog)
        with self.assertRaises(ValueError):
            loader.load_by_name("other-skill")

    def test_invalid_skill_is_skipped_without_blocking_others(self):
        other = self.skills / "good-skill"
        other.mkdir()
        (other / "SKILL.md").write_text(
            "---\nname: good-skill\ndescription: Still usable\n---\nOK\n",
            encoding="utf-8",
        )
        self.file.write_text(
            "---\nname: other\ndescription: Demo\n---\nHello\n",
            encoding="utf-8",
        )
        infos = self.loader.discover()
        self.assertEqual([info.name for info in infos], ["good-skill"])
        self.assertEqual(len(self.loader.errors), 1)

    def test_oversized_skill_is_rejected_when_loaded(self):
        info = self.loader.discover()[0]
        self.file.write_text(
            "---\nname: repo-debug\ndescription: A debug skill\n---\n"
            + ("A" * 34000), encoding="utf-8",
        )
        with self.assertRaises(ValueError):
            self.loader.load(info)

    def test_context_is_guidance_not_tool_grant(self):
        result = format_skill_context(
            self.loader.load_by_name("repo-debug")
        )
        self.assertIn("不授予写入权限", result)
        self.assertIn("Python 运行时强制执行所有安全规则", result)
        self.assertIn("# Debug workflow", result)
        self.assertNotIn("description: Analyze", result)

    def test_untrusted_symlink_folder_is_skipped(self):
        link = self.skills / "another-debug"
        try:
            link.symlink_to(self.skills / "repo-debug", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("Symlink creation is not permitted")
        self.assertEqual(len(self.loader.discover()), 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
