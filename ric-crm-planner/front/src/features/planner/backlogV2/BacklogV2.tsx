import { useEffect, useRef, useState } from "react";
import { Alert, Button, Checkbox, Empty, Input, Modal, Popconfirm, Select, Spin } from "antd";
import { api, explain, kind, label, path, type Member, type Row, type Tree } from "./api";
import Editor from "./Editor";
import "./backlog.scss";

type Props = { team?: number; teams: Member[]; members: Member[]; onTeam: (id: number) => void };
type Draft = { url: string; title: string; key: string };
const format = (date: string | null) => date?.split("-").reverse().join(".") || "—";

export default function BacklogV2({ team, teams, members, onTeam }: Props) {
  const [tree, setTree] = useState<Tree>();
  const [query, setQuery] = useState<Record<string, string>>({});
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [closed, setClosed] = useState<Set<string>>(new Set());
  const [draft, setDraft] = useState<Draft>();
  const [editing, setEditing] = useState<Row>();
  const [moving, setMoving] = useState<Row>();
  const [destination, setDestination] = useState<number>();
  const [index, setIndex] = useState(0);
  const lock = useRef(false);
  const dragged = useRef<Row | null>(null);
  const [target, setTarget] = useState("");
  const search = new URLSearchParams(Object.entries(query).filter(([,v]) => v)).toString();
  const refresh = () => setRevision(n => n + 1);
  useEffect(() => {
    if (!team) return;
    const controller = new AbortController();
    const { signal } = controller;
    setLoading(true);
    api<Tree>("teams/" + team + "/tree/?" + search, "GET", undefined, undefined, signal)
      .then(data => { if (!signal.aborted) setTree(data); })
      .catch(e => { if (!signal.aborted) { setTree(undefined); setError(explain(e)); } })
      .finally(() => { if (!signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [team, search, revision]);

  async function mutate(action: () => Promise<unknown>) {
    if (lock.current) return false;
    lock.current = true;
    setBusy(true);
    setError("");
    try {
      await action();
      refresh();
      return true;
    } catch (e) {
      setError(explain(e));
      refresh();
      return false;
    } finally {
      lock.current = false;
      setBusy(false);
    }
  }

  function add(url: string, text: string) {
    if (!tree?.permissions.can_create_stage || search) return null;
    if (draft?.url !== url) return <Button type="link" disabled={!!draft || busy} onClick={() => {
      setDraft({ url, title: "", key: crypto.randomUUID() });
    }}>＋ {text}</Button>;
    async function save() {
      if (!draft?.title.trim()) return;
      if (await mutate(() => api(url, "POST", { title: draft.title.trim() }, draft.key))) setDraft(undefined);
    }
    return <div className="bv-create">
      <Input autoFocus maxLength={255} aria-label={text} placeholder={text} value={draft.title} disabled={busy}
        onChange={e => setDraft({ url, title: e.target.value, key: crypto.randomUUID() })}
        onPressEnter={save} onKeyDown={e => { if (e.key === "Escape") setDraft(undefined); }} />
      <Button type="primary" loading={busy} disabled={!draft.title.trim()} onClick={save}>Сохранить</Button>
      <Button disabled={busy} onClick={() => setDraft(undefined)}>Отмена</Button>
    </div>;
  }

  const blocks = tree?.stages.flatMap(s => s.blocks.map(b => ({ ...b, caption: s.title + " / " + b.title }))) ?? [];
  const siblings = moving && "block_id" in moving ? blocks.find(b => b.id === destination)?.tasks
    : tree?.stages.find(s => s.id === destination)?.blocks;
  const count = (siblings?.length ?? 0) + (moving && "block_id" in moving && destination !== moving.block_id ? 1 : 0);

  function dropPosition(row: Row) {
    const source = dragged.current;
    if (!source || source === row || busy || search || draft) return;
    if ("block_id" in source) {
      if ("tasks" in row && row.status !== "completed" && row.id !== source.block_id)
        return { parent_id: row.id, position: row.tasks.length };
      if ("block_id" in row && blocks.find(b => b.id === row.block_id)?.status !== "completed")
        return { parent_id: row.block_id, position: row.position };
    }
    if ("tasks" in source && "tasks" in row && source.stage_id === row.stage_id)
      return { parent_id: row.stage_id, position: row.position };
  }

  function rows(row: Row, depth = 0, parent = ""): React.ReactNode {
    const id = path(row);
    const task = "block_id" in row;
    const group = !task;
    const status = task ? row.status.type : row.status;
    const person = task ? row.executor : "responsible" in row ? row.responsible : null;
    const open = !closed.has(id);
    return <tbody key={id} className={"bv-" + kind(row)}>
      <tr className={target === id ? "bv-target" : ""}
        onDragOver={e => {
          if (!dropPosition(row)) return;
          e.preventDefault();
          e.dataTransfer.dropEffect = "move";
          setTarget(id);
        }}
        onDragLeave={e => { if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setTarget(""); }}
        onDrop={e => {
          e.preventDefault();
          const source = dragged.current;
          const destination = dropPosition(row);
          dragged.current = null;
          setTarget("");
          if (source && destination) void mutate(() => api(path(source) + "move/", "POST", { ...destination, version: source.version }));
        }}>
        <td style={{ paddingLeft: 12 + depth * 20 }}>
          {group && <button className="bv-expand" disabled={!!draft} aria-expanded={open} aria-label={open ? "Свернуть" : "Развернуть"}
            onClick={() => { const next = new Set(closed); if (open) next.add(id); else next.delete(id); setClosed(next); }}>{open ? "⌄" : "›"}</button>}
          <button className="bv-title" onClick={() => setEditing(row)}>{row.title}</button>
          {"tasks" in row && <small>{parent}</small>}
          {task && row.work_items_total > 0 && <small>{row.work_items_done} из {row.work_items_total} выполнено</small>}
        </td>
        <td>{label[kind(row)]}</td><td>{person?.name || "—"}</td>
        <td>{format(row.start_date)}</td><td>{format(row.end_date)}</td>
        <td><span className={"bv-status " + status}>{task ? row.status.title : row.status_title}</span></td>
        <td>{task && <Checkbox aria-label={"На Канбан — " + row.title} checked={row.on_kanban}
          disabled={!row.permissions.can_edit || busy} onChange={e => mutate(() => api(id, "PATCH", { version: row.version, on_kanban: e.target.checked }))} />}</td>
        <td>
          {row.permissions.can_edit && !("blocks" in row) && !search && <Button type="text" title="Переместить" disabled={busy || !!draft}
            draggable={!busy && !draft}
            onDragStart={e => {
              dragged.current = row;
              e.dataTransfer.effectAllowed = "move";
              e.dataTransfer.setData("text/plain", id);
            }}
            onDragEnd={() => { dragged.current = null; setTarget(""); }}
            onClick={() => { setMoving(row); setDestination(task ? row.block_id : row.stage_id); setIndex(row.position); }}>↕</Button>}
          {row.permissions.can_delete && <Popconfirm title={"Удалить «" + row.title + "»?"} okText="Удалить" cancelText="Отмена"
            description={task ? "Работы этой задачи также будут удалены." : undefined}
            onConfirm={() => mutate(() => api(id + "?version=" + row.version, "DELETE"))}>
            <Button type="text" danger disabled={busy} title="Удалить">×</Button></Popconfirm>}
        </td>
      </tr>
    </tbody>;
  }

  function branch(row: Row, depth = 0, parent = ""): React.ReactNode {
    const id = path(row);
    const children = "blocks" in row ? row.blocks : "tasks" in row ? row.tasks : null;
    const create = children && row.status !== "completed" && row.permissions.can_edit && !search && tree?.permissions.can_create_stage;
    return [rows(row, depth, parent), children && !closed.has(id) && [
      children.map(child => branch(child, depth + 1, row.title)),
      create && <tbody key={id + "add"}><tr><td colSpan={8} style={{ paddingLeft: 24 + depth * 20 }}>
        {"blocks" in row ? add(id + "blocks/", "Добавить блок задач") : add(id + "tasks/", "Добавить задачу")}
      </td></tr></tbody>
    ]];
  }

  const filter = (name: string, value: string) => { setQuery({ ...query, [name]: value }); setError(""); };
  const alert = error && <Alert key={revision} type="error" title={error} closable onClose={() => setError("")} />;
  return <section className="bv">
    <div className="bv-toolbar">
      <Select aria-label="Команда" placeholder="Команда" options={teams} value={team} onChange={onTeam} disabled={busy || !!draft} />
      {team && !draft && <>
        <Select mode="multiple" placeholder="Исполнитель" options={members} allowClear maxTagCount={1}
          value={query.executor ? query.executor.split(",").map(Number) : []} onChange={v => filter("executor", v.join(","))} />
        <Select placeholder="Статус" allowClear value={query.status || undefined} onChange={v => filter("status", v || "")}
          options={[{ value: "new", label: "Новая задача" }, { value: "completed", label: "Завершена" }]} />
        <input aria-label="С даты" type="date" title="Начало периода" value={query.date_from || ""} max={query.date_to} onChange={e => filter("date_from", e.target.value)} />
        <input aria-label="По дату" type="date" title="Конец периода" value={query.date_to || ""} min={query.date_from} onChange={e => filter("date_to", e.target.value)} />
        <Select placeholder="Канбан" allowClear value={query.on_kanban || undefined} onChange={v => filter("on_kanban", v || "")}
          options={[{ value: "true", label: "На Канбане" }, { value: "false", label: "Вне Канбана" }]} />
        {search && <Button onClick={() => { setQuery({}); setError(""); }}>Сбросить</Button>}
      </>}
    </div>
    {!editing && !moving && alert}
    {!team ? <Empty description="Выберите команду для просмотра бэклога" /> : <Spin spinning={loading}>
      {tree ? <>
        <div className="bv-scroll"><table><thead><tr>{["Название", "Тип", "Ответственный / Исполнитель", "Начало", "Окончание", "Статус", "На Канбан", ""].map(h => <th key={h}>{h}</th>)}</tr></thead>
          {tree.stages.map(s => branch(s))}
        </table></div>
        {!tree.stages.length && <Empty description={search ? "Нет задач по выбранным фильтрам" : "Этап → Блок задач → Задача → Чек-лист"} />}
        {add("teams/" + team + "/stages/", "Добавить этап")}
      </> : !loading && <Button onClick={() => { setError(""); refresh(); }}>Повторить загрузку</Button>}
    </Spin>}
    {editing && <Editor row={editing} members={members} refresh={refresh} close={() => setEditing(undefined)} />}
    {moving && <Modal open title="Переместить" okText="Переместить" cancelText="Отмена" confirmLoading={busy}
      onCancel={() => setMoving(undefined)} okButtonProps={{disabled: !count}}
      onOk={async () => { if (await mutate(() => api(path(moving) + "move/", "POST", { parent_id: destination, position: index, version: moving.version }))) setMoving(undefined); }}>
      {alert}
      {"block_id" in moving && <Select style={{width:"100%"}} value={destination} onChange={v => { setDestination(v); setIndex(0); }}
        options={blocks.map(b => ({ value: b.id, label: b.caption, disabled: b.status === "completed" }))} />}
      <Select style={{width:"100%", marginTop: 12}} value={index} onChange={setIndex}
        options={Array.from({ length: count }, (_, i) => ({ value: i, label: "Позиция " + (i + 1) }))} />
    </Modal>}
  </section>;
}
