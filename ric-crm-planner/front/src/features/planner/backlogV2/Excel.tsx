import { useRef, useState } from "react";
import { createPortal } from "react-dom";
import { Alert, Button, Modal } from "antd";
import { DownloadOutlined, UploadOutlined } from "@ant-design/icons";
import { api, explain, type Tree, type Row } from "./api";

const header = [
  "Тип",
  "Название",
  "Описание",
  "Начало",
  "Окончание",
  "Ответственный",
  "Исполнитель",
  "Канбан",
  "Статус",
];
const levels = ["Этап", "Блок задач", "Задача"];
type Entry = { level: number; title: string; description: string; start: string; end: string; key: string };
type Props = { team: number; teamName: string; tree: Tree; refresh: () => void; filtered: boolean };

function date(value: unknown) {
  if (!value) return "";
  const d = value instanceof Date ? value.toISOString().slice(0, 10) : String(value);
  if (
    !/^\d{4}-\d{2}-\d{2}$/.test(d) ||
    !Number.isFinite(Date.parse(d)) ||
    new Date(d).toISOString().slice(0, 10) !== d
  )
    throw Error("Даты должны быть в формате ГГГГ-ММ-ДД.");
  return d;
}

export default function Excel({ team, teamName, tree, refresh, filtered }: Props) {
  const file = useRef<HTMLInputElement>(null);
  const [preview, setPreview] = useState<Entry[]>([]);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState(0);
  const parents = useRef([team, 0, 0]);
  const slot = document.getElementById("planner-excel");
  async function download() {
    setBusy(true);
    try {
      const { default: write } = await import("write-excel-file/browser");
      const data = [header];
      function append(row: Row, level: number) {
        data.push([
          levels[level],
          row.title,
          row.description,
          row.start_date || "",
          row.end_date || "",
          "responsible" in row ? row.responsible?.name || "" : "",
          "executor" in row ? row.executor?.name || "" : "",
          "on_kanban" in row ? (row.on_kanban ? "Да" : "Нет") : "",
          "executor" in row ? row.status.title : row.status_title,
        ]);
        if ("blocks" in row) row.blocks.forEach((b) => append(b, 1));
        if ("tasks" in row) row.tasks.forEach((t) => append(t, 2));
      }
      tree.stages.forEach((s) => append(s, 0));
      await write(data.map((r) => r.map((value) => ({ value, type: String })))).toFile(
        "Бэклог — " + teamName + ".xlsx",
      );
    } catch {
      setError("Не удалось выгрузить таблицу.");
    } finally {
      setBusy(false);
    }
  }
  async function read(input: File) {
    setBusy(true);
    setError("");
    setDone(0);
    parents.current = [team, 0, 0];
    try {
      const { readSheet } = await import("read-excel-file/browser");
      const [columns, ...rows] = await readSheet(input);
      if (columns?.[0] !== header[0] || columns?.[1] !== header[1])
        throw Error("Используйте формат выгрузки. Первые столбцы — Тип и Название.");
      let previous = -1;
      const entries: Entry[] = [];
      rows.forEach((r, i) => {
        if (!r.some((v) => v != null)) return;
        const level = levels.indexOf(String(r[0]).trim()),
          title = String(r[1] ?? "").trim();
        if (level < 0 || level > previous + 1 || !title || title.length > 255)
          throw Error("Проверьте тип, название и вложенность в строке " + (i + 2));
        const start = level === 2 ? date(r[3]) : "",
          end = level === 2 ? date(r[4]) : "";
        if (start && end && start > end) throw Error("Ошибочные сроки в строке " + (i + 2));
        entries.push({ level, title, description: String(r[2] ?? ""), start, end, key: crypto.randomUUID() });
        previous = level;
      });
      if (!entries.length) throw Error("В таблице нет данных.");
      setPreview(entries);
    } catch (e) {
      setError(e instanceof Error ? e.message : "Не удалось прочитать файл.");
    } finally {
      setBusy(false);
    }
  }
  async function upload() {
    setBusy(true);
    setError("");
    try {
      for (let i = done; i < preview.length; i++) {
        const { level, title, description, start, end, key } = preview[i];
        const url =
          ["teams", "stages", "blocks"][level] +
          "/" +
          parents.current[level] +
          "/" +
          ["stages", "blocks", "tasks"][level] +
          "/";
        const result = await api<{ id: number }>(
          url,
          "POST",
          {
            title,
            description,
            ...(level === 2 ? { start_date: start || null, end_date: end || null } : {}),
          },
          key,
        );
        parents.current[level + 1] = result.id;
        setDone(i + 1);
      }
      setPreview([]);
      setDone(0);
    } catch (e) {
      setError(explain(e));
    } finally {
      refresh();
      setBusy(false);
    }
  }
  if (!slot) return null;
  return createPortal(
    <>
      <input
        hidden
        ref={file}
        type="file"
        accept=".xlsx"
        onChange={(e) => {
          const f = e.target.files?.[0];
          e.target.value = "";
          if (f) void read(f);
        }}
      />
      {tree.permissions.can_create_stage && (
        <Button
          icon={<UploadOutlined />}
          disabled={busy || filtered}
          title={filtered ? "Сначала сбросьте фильтры" : undefined}
          onClick={() => file.current?.click()}
        >
          Импорт из Excel
        </Button>
      )}
      <Button icon={<DownloadOutlined />} disabled={busy} onClick={download}>
        Экспорт в Excel
      </Button>
      <Modal
        title={"Импорт в команду «" + teamName + "»"}
        open={!!preview.length || !!error}
        onCancel={() => {
          if (!busy) {
            setPreview([]);
            setError("");
          }
        }}
        closable={!busy}
        cancelText="Закрыть"
        cancelButtonProps={{ disabled: busy }}
        okButtonProps={{ disabled: !preview.length }}
        confirmLoading={busy}
        onOk={upload}
        okText={done ? "Продолжить" : "Создать записи"}
      >
        {error && <Alert type="error" title={error} />}
        {!!preview.length && (
          <>
            <p>
              Будут созданы новые записи, включая совпадающие названия. Переносятся структура, названия,
              описания и даты задач. Назначения, статусы, Канбан и работы не импортируются.
            </p>
            <p>
              Сохранено {done} из {preview.length}. При прерывании сохранённые строки останутся в команде.
            </p>
            <div style={{ maxHeight: 280, overflow: "auto" }}>
              {preview.map((r) => (
                <div key={r.key} style={{ paddingLeft: r.level * 16 }}>
                  {levels[r.level]} · {r.title}
                </div>
              ))}
            </div>
          </>
        )}
      </Modal>
    </>,
    slot,
  );
}
