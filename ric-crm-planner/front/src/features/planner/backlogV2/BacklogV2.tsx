import { useEffect, useRef, useState } from "react";
import { Alert, Button, Empty, Modal, Select, Spin } from "antd";
import { api, explain, path, type Member, type Row, type Tree } from "./api";
import Editor from "./Editor";
import Grid from "./Grid";
import Filters from "./Filters";
import Excel from "./Excel";
import "./backlog.scss";

type Props = { team?: number; teamName: string; members: Member[] };
export default function BacklogV2({ team, teamName, members }: Props) {
  const [tree, setTree] = useState<Tree>();
  const [query, setQuery] = useState<Record<string, string>>({});
  const [revision, setRevision] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const [editing, setEditing] = useState<Row>();
  const [moving, setMoving] = useState<Row>();
  const [destination, setDestination] = useState<number>();
  const [index, setIndex] = useState(0);
  const lock = useRef(false);
  const search = new URLSearchParams(Object.entries(query).filter(([, v]) => v)).toString();
  const refresh = () => setRevision((n) => n + 1);
  useEffect(() => {
    if (!team) return;
    const controller = new AbortController();
    const { signal } = controller;
    setLoading(true);
    api<Tree>("teams/" + team + "/tree/?" + search, "GET", undefined, undefined, signal)
      .then((data) => {
        if (!signal.aborted) setTree(data);
      })
      .catch((e) => {
        if (!signal.aborted) {
          setTree(undefined);
          setError(explain(e));
        }
      })
      .finally(() => {
        if (!signal.aborted) setLoading(false);
      });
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

  const blocks =
    tree?.stages.flatMap((s) => s.blocks.map((b) => ({ ...b, caption: s.title + " / " + b.title }))) ?? [];
  const siblings =
    moving && "block_id" in moving
      ? blocks.find((b) => b.id === destination)?.tasks
      : tree?.stages.find((s) => s.id === destination)?.blocks;
  const count =
    (siblings?.length ?? 0) + (moving && "block_id" in moving && destination !== moving.block_id ? 1 : 0);

  const stage = tree?.stages.find(
    (s) =>
      s === editing ||
      s.blocks.some((b) => b === editing || b.tasks.some((t) => t === editing)) ||
      (editing && "block_id" in editing && s.blocks.some((b) => b.id === editing.block_id)) ||
      (editing && "stage_id" in editing && editing.stage_id === s.id),
  );
  const block = editing && "block_id" in editing ? blocks.find((b) => b.id === editing.block_id) : undefined;
  function move(row: Row) {
    if ("blocks" in row) return;
    setMoving(row);
    setDestination("block_id" in row ? row.block_id : row.stage_id);
    setIndex(row.position);
  }
  const alert = error && <Alert type="error" title={error} closable onClose={() => setError("")} />;
  if (!team) return <Empty description="Выберите команду для просмотра бэклога" />;
  return (
    <section className="bv">
      <div className="bv-actions">
        <Filters
          members={members}
          query={query}
          disabled={busy}
          apply={(v) => {
            setError("");
            setQuery(v);
          }}
        />
        {search && (
          <Button type="text" onClick={() => setQuery({})}>
            Сбросить всё
          </Button>
        )}
        {tree && <Excel tree={tree} team={team} teamName={teamName} refresh={refresh} filtered={!!search} />}
      </div>
      {!editing && !moving && alert}
      <Spin spinning={loading}>
        {tree ? (
          <>
            {!tree.stages.length && (
              <Empty
                description={
                  search ? "Нет задач по выбранным фильтрам" : "Этап → Блок задач → Задача → Чек-лист"
                }
              />
            )}
            <Grid
              members={members}
              rows={tree.stages}
              root={"teams/" + team + "/stages/"}
              busy={busy}
              create={tree.permissions.can_create_stage}
              filtered={!!search}
              mutate={mutate}
              edit={setEditing}
              move={move}
            />
          </>
        ) : (
          !loading && (
            <Button
              onClick={() => {
                setError("");
                refresh();
              }}
            >
              Повторить загрузку
            </Button>
          )
        )}
      </Spin>
      {editing && (
        <Editor
          key={path(editing)}
          row={editing}
          members={members}
          stage={stage?.title}
          block={block?.title}
          refresh={refresh}
          edit={setEditing}
          move={!search ? move : undefined}
          close={() => setEditing(undefined)}
        />
      )}
      {moving && (
        <Modal
          open
          title="Переместить"
          okText="Переместить"
          cancelText="Отмена"
          confirmLoading={busy}
          onCancel={() => setMoving(undefined)}
          okButtonProps={{ disabled: !count }}
          onOk={async () => {
            if (
              await mutate(() =>
                api(path(moving) + "move/", "POST", {
                  parent_id: destination,
                  position: index,
                  version: moving.version,
                }),
              )
            )
              setMoving(undefined);
          }}
        >
          {alert}
          {"block_id" in moving && (
            <Select
              style={{ width: "100%" }}
              value={destination}
              onChange={(v) => {
                setDestination(v);
                setIndex(0);
              }}
              options={blocks.map((b) => ({
                value: b.id,
                label: b.caption,
                disabled: b.status === "completed",
              }))}
            />
          )}
          <Select
            style={{ width: "100%", marginTop: 12 }}
            value={index}
            onChange={setIndex}
            options={Array.from({ length: count }, (_, i) => ({ value: i, label: "Позиция " + (i + 1) }))}
          />
        </Modal>
      )}
    </section>
  );
}
