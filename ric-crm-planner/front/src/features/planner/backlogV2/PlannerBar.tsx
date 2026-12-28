import { useState } from "react";
import { Button, Dropdown, Modal, Select } from "antd";
import {
  BarsOutlined,
  FolderOutlined,
  InfoCircleOutlined,
  MoreOutlined,
  ProjectOutlined,
  TeamOutlined,
  UnorderedListOutlined,
} from "@ant-design/icons";
import type { PlannerTab } from "../planner.types";
import type { Member } from "./api";

type Props = {
  team?: number;
  options: (Member & { project: number; projectName: string })[];
  select: (id: number) => void;
  tab: PlannerTab;
  change: (tab: PlannerTab) => void;
  classic: boolean;
  toggle: () => void;
  settings?: () => void;
  curator?: string;
  members: string[];
};

export default function PlannerBar({
  team,
  options,
  select,
  tab,
  change,
  classic,
  toggle,
  settings,
  curator,
  members,
}: Props) {
  const [about, setAbout] = useState(false);
  const current = options.find((o) => o.value === team);
  const projects = new Map(options.map((o) => [o.project, o.projectName]));
  const tabs = [
    ["backlog", "Бэклог", <UnorderedListOutlined />],
    ["kanban", "Канбан", <ProjectOutlined />],
    ["gantt", "Гант", <BarsOutlined />],
  ] as const;
  return (
    <header className="bv-bar">
      <div className="bv-line">
        <Select
          prefix={<FolderOutlined />}
          aria-label="Проект"
          placeholder="Проект"
          value={current?.project}
          options={Array.from(projects, ([value, label]) => ({ value, label }))}
          onChange={(id) => {
            const first = options.find((o) => o.project === id);
            if (first) select(first.value);
          }}
        />
        <Select
          prefix={<TeamOutlined />}
          aria-label="Команда"
          placeholder="Команда"
          value={team}
          options={options.filter((o) => o.project === current?.project)}
          onChange={select}
        />
        <Dropdown
          trigger={["click"]}
          menu={{
            items: [
              { key: "teams", label: "Команды", onClick: () => change("teams") },
              { key: "classic", label: classic ? "Новая версия" : "Прежняя версия", onClick: toggle },
              ...(settings ? [{ key: "settings", label: "Настройка", onClick: settings }] : []),
            ],
          }}
        >
          <Button type="text" icon={<MoreOutlined />} aria-label="Меню планировщика" />
        </Dropdown>
      </div>
      <nav className="bv-line" aria-label="Представление планировщика">
        {tabs.map(([id, text, icon]) => (
          <Button key={id} type="text" icon={icon} aria-pressed={tab === id} onClick={() => change(id)}>
            {text}
          </Button>
        ))}
        <Button type="text" icon={<InfoCircleOutlined />} onClick={() => setAbout(true)}>
          Описание проекта
        </Button>
        <div id="planner-excel" />
      </nav>
      <Modal title="Описание проекта" open={about} footer={null} onCancel={() => setAbout(false)}>
        <h3>{current?.projectName}</h3>
        <p>Команда — {current?.label || "не выбрана"}</p>
        <p>Куратор — {curator || "не назначен"}</p>
        <h4>Состав команды</h4>
        {members.map((m, i) => (
          <p key={i}>{m}</p>
        ))}
        <Button onClick={() => change("teams")}>Перейти к командам</Button>
      </Modal>
    </header>
  );
}
