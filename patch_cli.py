"""Apply the CLI error-message patch to redslang_compiler.py.

Run from the repo root:  python patch_cli.py
Edits the file in place (UTF-8, line endings preserved). Each replacement must
match exactly once or nothing is written. Delete this script afterwards.
"""
import sys

PATH = "redslang_compiler.py"

EDITS = [
    # 1. usage / help / version / --dis argument checks
    (
'''    if len(sys.argv) < 2:
        print("usage: python3 redslang_bytecode.py <file.rsl>")
        print("       python3 redslang_bytecode.py --dis <file.rslc>")
        sys.exit(1)

    if sys.argv[1] == "--dis":
        # Disassemble mode
        d = Disassembler()
        d.disassemble(sys.argv[2])
    else:
''',
'''    if len(sys.argv) < 2 or sys.argv[1] in ("-h", "--help"):
        print("usage: redslang_compiler <file.rsl>")
        print("       redslang_compiler --dis <file.rslc>")
        print("       redslang_compiler --version")
        sys.exit(0 if len(sys.argv) >= 2 else 1)

    if sys.argv[1] == "--version":
        print(f"RedSlang compiler v{COMPILER_VERSION}  (bytecode {VERSION_MAJOR}.{VERSION_MINOR})")
        sys.exit(0)

    if sys.argv[1] == "--dis":
        # Disassemble mode
        if len(sys.argv) < 3:
            print("error: --dis needs a .rslc file"); sys.exit(1)
        if not os.path.isfile(sys.argv[2]):
            print(f"error: file not found: {sys.argv[2]}"); sys.exit(1)
        d = Disassembler()
        d.disassemble(sys.argv[2])
    else:
'''),
    # 2. source file checks
    (
'''        rsl_path = sys.argv[1]
        with open(rsl_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
''',
'''        rsl_path = sys.argv[1]
        if not rsl_path.lower().endswith(".rsl"):
            print(f"error: expected a .rsl source file, got: {rsl_path}"); sys.exit(1)
        if not os.path.isfile(rsl_path):
            print(f"error: file not found: {rsl_path}"); sys.exit(1)
        try:
            with open(rsl_path, "r", encoding="utf-8") as f:
                lines = f.readlines()
        except UnicodeDecodeError:
            print(f"error: {rsl_path} is not valid UTF-8 text"); sys.exit(1)
        except OSError as e:
            print(f"error: cannot read {rsl_path}: {e.strerror}"); sys.exit(1)
'''),
    # 3. output path: never derive it with str.replace (could overwrite the source)
    (
'''        out_path = rsl_path.replace(".rsl", ".rslc")
''',
'''        out_path = os.path.splitext(rsl_path)[0] + ".rslc"
'''),
]

with open(PATH, "r", encoding="utf-8", newline="") as f:
    text = f.read()

crlf = "\r\n" in text
for i, (old, new) in enumerate(EDITS, 1):
    if crlf:
        old, new = old.replace("\n", "\r\n"), new.replace("\n", "\r\n")
    n = text.count(old)
    if n != 1:
        sys.exit(f"edit {i}: expected 1 match, found {n}. Nothing written.")
    text = text.replace(old, new)

with open(PATH, "w", encoding="utf-8", newline="") as f:
    f.write(text)
print(f"patched {PATH} ({len(EDITS)} edits)")
