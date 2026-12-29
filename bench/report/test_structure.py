from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from structure import functions, shared_sources, source_stats


class InventoryTests(unittest.TestCase):
    def test_foreign_declarations_comments_and_closures_do_not_add_decisions(self):
        rows, imports = functions("""
        extern "C" {
            fn external(a: u64);
        }
        fn checked() {
            // if false { condition } else …
            let label = "if }";
            catch_unwind(move || { call()? });
            if first || second { return }
        }
        """)
        self.assertEqual(imports, 1)
        self.assertEqual(set(rows), {"checked"})
        self.assertEqual(rows["checked"]["decisions"], 3)

    def test_service_annotations_and_match_choices(self):
        rows, imports = functions("""
        priv extern service Blocks {
            fn query(a: u64) -> i32 = "native"
        }
        priv fn policy(a: u64) -> i32 needs { Blocks } {
            match a {
                0 => 1
                1 => 2
                _ => 3
            }
        }
        """)
        self.assertEqual(imports, 1)
        self.assertEqual(rows["policy"]["decisions"], 2)

    def test_inventory_covers_the_current_implementations_and_shared_host(self):
        shared = shared_sources()
        self.assertTrue(shared["C"] > 0 and shared["Swift"] > 0)
        for engine in ("blood", "rust"):
            stats = source_stats(engine)
            self.assertEqual(stats["imports"], 8)
            self.assertEqual(stats["exports"], 4)
            self.assertTrue({"load", "save", "algorithm"} <= set(stats["breakdown"]))
            self.assertGreater(stats["code_lines"], stats["functions"])
            self.assertEqual(stats["decisions"]["loops"], 2 if engine == "blood" else 3)
