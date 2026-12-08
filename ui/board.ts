// Kanban board data, parsed from the repo's KANBAN.md (single source of
// truth). Pure function — no DOM, no React — so bun test can cover it.
// The console imports the markdown with Vite's ?raw import and renders it;
// editing tasks still happens in KANBAN.md, then `bun run build`.

export interface BoardTask {
  done: boolean;
  text: string;
}

export interface BoardColumn {
  name: string;
  tasks: BoardTask[];
}

export const BOARD_ORDER = ["To Do", "In Progress", "Blocked", "Done"];

export function parseKanban(md: string): BoardColumn[] {
  const columns: BoardColumn[] = [];
  let current: BoardColumn | null = null;
  for (const rawLine of md.split("\n")) {
    const line = rawLine.replace(/\r$/, "");
    const heading = line.match(/^##\s+(.+?)\s*$/);
    if (heading) {
      current = { name: heading[1], tasks: [] };
      columns.push(current);
      continue;
    }
    if (!current) continue;
    const item = line.match(/^-\s*\[( |x|X)\]\s+(.+?)\s*$/);
    if (item) {
      current.tasks.push({ done: item[1].toLowerCase() === "x", text: item[2] });
      continue;
    }
    // Indented continuation line: joins the previous task's text.
    if (/^\s+\S/.test(line) && current.tasks.length > 0) {
      const last = current.tasks[current.tasks.length - 1];
      last.text += " " + line.trim();
    }
  }
  return columns
    .filter((c) => BOARD_ORDER.includes(c.name))
    .sort((a, b) => BOARD_ORDER.indexOf(a.name) - BOARD_ORDER.indexOf(b.name));
}
