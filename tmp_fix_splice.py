p = r'C:\Github\AI-Helper\gui_overlay.py'
tb = r'C:\Github\AI-Helper\tab_body.txt'
with open(p, 'r', encoding='utf-8') as f:
    lines = f.readlines()
with open(tb, 'r', encoding='utf-8') as f:
    tab = f.readlines()
idx = None
for i, l in enumerate(lines):
    if '# ---- saved values ----' in l:
        idx = i
        break
assert idx is not None, 'saved values marker not found'
assert 'action_rows' in lines[idx], 'expected broken glued line'
replacement = tab + ['    # ---- saved values ----\n']
lines[idx:idx + 1] = replacement
with open(p, 'w', encoding='utf-8') as f:
    f.writelines(lines)
print('fixed OK')
