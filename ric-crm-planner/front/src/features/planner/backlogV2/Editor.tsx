import { useEffect, useRef, useState } from "react";
import { Alert, Button, Checkbox, Input, Modal, Popconfirm, Select } from "antd";
import { api, explain, kind, label, path, type Member, type Row, type Task, type Work } from "./api";

type Props = { row: Row; members: Member[]; close: () => void; refresh: () => void };

export default function Editor({ row, members, close, refresh }: Props) {
  const task = "block_id" in row;
  const person = task ? row.executor : "responsible" in row ? row.responsible : null;
  const [owner, setOwner] = useState(person?.id);
  const [title, setTitle] = useState(row.title);
  const [description, setDescription] = useState(row.description);
  const [start, setStart] = useState(row.start_date || "");
  const [end, setEnd] = useState(row.end_date || "");
  const [work, setWork] = useState<Work[]>();
  const [revision, setRevision] = useState(0);
  const [newWork, setNewWork] = useState("");
  const [rename, setRename] = useState<Work>();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const workKey = useRef("");
  const completeKey = useRef("");
  const url = path(row);
  const editable = row.permissions.can_edit;
  const invalid = !!(task && start && end && end < start);

  useEffect(() => {
    if (!task) return;
    const controller = new AbortController();
    const { signal } = controller;
    api<Task & { work_items: Work[] }>(url, "GET", undefined, undefined, signal)
      .then(data => { if (!signal.aborted) setWork(data.work_items); })
      .catch(e => { if (!signal.aborted) setError(explain(e)); });
    return () => controller.abort();
  }, [url, task, revision]);

  async function submit(action: () => Promise<unknown>, finish = false) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await action();
      refresh();
      if (finish) close();
      else {
        setWork(undefined);
        setRevision(n => n + 1);
      }
    } catch (e) {
      setError(explain(e));
      refresh();
    } finally { setBusy(false); }
  }
  function save() {
    const extra = task ? { start_date: start || null, end_date: end || null, executor_id: owner ?? null }
      : "tasks" in row ? { responsible_id: owner ?? null } : {};
    return submit(() => api(url, "PATCH", { title: title.trim(), description, version: row.version, ...extra }), true);
  }
  function addWork() {
    if (!newWork.trim()) return;
    workKey.current ||= crypto.randomUUID();
    return submit(async () => {
      await api(url + "work-items/", "POST", { title: newWork.trim() }, workKey.current);
      workKey.current = "";
      setNewWork("");
    });
  }
  const dirty = title !== row.title || description !== row.description || owner !== person?.id ||
    start !== (row.start_date || "") || end !== (row.end_date || "");
  return <Modal open width={640} title={label[kind(row)]} onCancel={() => { if (!busy) close(); }}
    footer={<div className="bv-footer">
      {task && row.permissions.can_complete && <Popconfirm title="Завершить задачу?" description="Вернуть её в работу через этот интерфейс нельзя."
        okText="Завершить" cancelText="Отмена" onConfirm={() => {
          completeKey.current ||= crypto.randomUUID();
          return submit(() => api(url + "complete/", "POST", { version: row.version }, completeKey.current), true);
        }}>
        <Button disabled={busy || dirty || !!newWork || !!rename} title={dirty ? "Сначала сохраните изменения" : ""}>Завершить задачу</Button>
      </Popconfirm>}
      <Button onClick={close} disabled={busy}>Закрыть</Button>
      {editable && <Button type="primary" loading={busy} disabled={!title.trim() || invalid || !dirty || !!rename || !!newWork} onClick={save}>Сохранить</Button>}
    </div>}>
    <div className="bv-form">
      {error && <Alert type="error" title={error} />}
      <label>Название<Input value={title} maxLength={255} disabled={!editable || busy} onChange={e => setTitle(e.target.value)} /></label>
      <label>Описание<Input.TextArea autoSize={{minRows: 2, maxRows: 6}} disabled={!editable || busy} value={description} onChange={e => setDescription(e.target.value)} /></label>
      {!("blocks" in row) && <label>{task ? "Исполнитель" : "Ответственный"}
        <Select allowClear showSearch optionFilterProp="label" placeholder="Не назначен" disabled={!editable || busy}
          options={person && !members.some(m => m.value === person.id) ? [...members, {value: person.id, label: person.name}] : members}
          value={owner} onChange={setOwner} /></label>}
      {task && <>
        <div className="bv-dates">
          <label>Начало<input type="date" disabled={!editable || busy} value={start} onChange={e => setStart(e.target.value)} /></label>
          <label>Окончание<input type="date" disabled={!editable || busy} value={end} onChange={e => setEnd(e.target.value)} /></label>
        </div>
        {invalid && <Alert type="warning" title="Окончание не может быть раньше начала" />}
        <strong>Чек-лист {work && " · " + work.filter(w => w.is_done).length + " из " + work.length}</strong>
        {!work && !error && "Загрузка…"}
        {!work && error && <Button onClick={() => { setError(""); setRevision(n => n + 1); }}>Загрузить снова</Button>}
        {work?.map(w => {
          const endpoint = "work-items/" + w.id + "/";
          return <div key={w.id} className="bv-work">
            {rename?.id === w.id ? <>
              <Input maxLength={255} value={rename.title} onChange={e => setRename({ ...rename, title: e.target.value })} />
              <Button disabled={busy || !rename.title.trim()} onClick={() => submit(async () => {
                await api(endpoint, "PATCH", { title: rename.title.trim(), version: w.version });
                setRename(undefined);
              })}>Сохранить</Button>
              <Button disabled={busy} onClick={() => setRename(undefined)}>Отмена</Button>
            </> : <>
              <Checkbox checked={w.is_done} disabled={!editable || busy} onChange={() => submit(() => api(endpoint, "PATCH", { is_done: !w.is_done }))}>{w.title}</Checkbox>
              {editable && <Button type="text" disabled={busy || !!rename} onClick={() => setRename(w)}>Изменить</Button>}
              {editable && <Popconfirm title="Удалить работу?" okText="Удалить" cancelText="Отмена" onConfirm={() => submit(() => api(endpoint, "DELETE"))}>
                <Button type="text" danger disabled={busy} title="Удалить работу">×</Button></Popconfirm>}
            </>}
          </div>;
        })}
        {editable && work && <div className="bv-work">
          <Input maxLength={255} placeholder="Новая работа" disabled={busy} value={newWork} onPressEnter={addWork}
            onChange={e => { workKey.current = ""; setNewWork(e.target.value); }} />
          <Button disabled={!newWork.trim() || busy} onClick={addWork}>Добавить</Button>
        </div>}
      </>}
    </div>
  </Modal>;
}
