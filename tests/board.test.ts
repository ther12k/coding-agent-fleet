import { test, expect } from "bun:test";
import { parseKanban } from "../ui/board";

const SAMPLE = `# Project — Kanban

## To Do

- [ ] Deploy the broker
- [ ] Connect the workers
  with real tokens
  and manifests

## In Progress

- (empty)

## Blocked

- [ ] CI upload is blocked
  by a 403

## Done

- [x] Broker prototype
- [X] Console
`;

test("parseKanban returns the four columns in order", () => {
  const cols = parseKanban(SAMPLE);
  expect(cols.map((c) => c.name)).toEqual(["To Do", "In Progress", "Blocked", "Done"]);
});

test("parseKanban reads done flags and joins continuations", () => {
  const cols = parseKanban(SAMPLE);
  const todo = cols[0].tasks;
  expect(todo).toHaveLength(2);
  expect(todo[0]).toEqual({ done: false, text: "Deploy the broker" });
  expect(todo[1].text).toBe("Connect the workers with real tokens and manifests");
  expect(cols[3].tasks).toEqual([
    { done: true, text: "Broker prototype" },
    { done: true, text: "Console" },
  ]);
});

test("parseKanban ignores non-task lines and unknown sections", () => {
  const cols = parseKanban(SAMPLE + "\n## Notes\n\n- just a bullet, not a task\n");
  expect(cols).toHaveLength(4);
  expect(cols[1].tasks).toHaveLength(0); // "(empty)" is not a task
});
