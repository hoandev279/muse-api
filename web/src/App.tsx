import { Anchor, AppShell, Badge, Center, Group, Loader, Paper, Stack, Tabs, Text, Tooltip } from "@mantine/core";
import {
  IconAutomaticGearbox,
  IconLogout,
  IconPhoto,
  IconServer,
  IconSettings,
  IconSparkles,
  IconUser,
  IconUsersGroup,
} from "@tabler/icons-react";
import { Suspense, lazy, useEffect } from "react";
import { Route, Routes, useLocation, useNavigate } from "react-router-dom";

import MuseLogo from "./components/MuseLogo";
import { useLiveStatus } from "./live";
import { useMe, useRuntime } from "./queries";

const GeneratePage = lazy(() => import("./pages/GeneratePage"));
const AssetsPage = lazy(() => import("./pages/AssetsPage"));
const AccountsPage = lazy(() => import("./pages/AccountsPage"));
const ProxiesPage = lazy(() => import("./pages/ProxiesPage"));
const WorkersPage = lazy(() => import("./pages/WorkersPage"));
const SettingsPage = lazy(() => import("./pages/SettingsPage"));

const TABS = [
  { path: "/", label: "Tạo ảnh / video", icon: IconSparkles },
  { path: "/assets", label: "Assets", icon: IconPhoto },
  { path: "/accounts", label: "Tài khoản", icon: IconUsersGroup },
  { path: "/proxies", label: "Proxy", icon: IconAutomaticGearbox },
  { path: "/workers", label: "Máy worker", icon: IconServer },
  { path: "/settings", label: "Cấu hình", icon: IconSettings },
];
const APP_TITLE = "Muse AI · Media Generator";

function currentTab(pathname: string): string {
  const path = `/${pathname.replace(/^\/+|\/+$/g, "").toLowerCase()}`;
  return TABS.some((tab) => tab.path === path) ? path : "/";
}

function Header() {
  const me = useMe();
  const runtime = useRuntime();
  const live = useLiveStatus();
  const data = runtime.data;
  return (
    <Group h="100%" px="md" justify="space-between" wrap="nowrap">
      <Group gap={10} wrap="nowrap">
        <MuseLogo size={34} />
        <Stack gap={0}>
          <Text fw={800} size="lg" lh={1.1} className="brand-word">
            Muse AI
          </Text>
          <Text size="xs" c="muse.2" lh={1.2}>
            Media Generator
          </Text>
        </Stack>
      </Group>
      <Group gap="md" wrap="nowrap">
        {data && (
          <Text size="sm" c="muse.1" visibleFrom="sm">
            {data.accounts ? `${data.accounts} account · ${data.quota_per_day} video/ngày · ${data.threads} luồng` : "Chưa nạp account"}
          </Text>
        )}
        {data?.running && (
          <Badge color="pink" variant="filled">
            Đang chạy
          </Badge>
        )}
        <Tooltip label={live === "open" ? "Đang nhận cập nhật trực tiếp" : "Mất kết nối, đang nối lại…"}>
          <Badge color={live === "open" ? "green" : "orange"} variant="light">
            {live === "open" ? "Trực tiếp" : "Đang nối lại"}
          </Badge>
        </Tooltip>
        {me.data && (
          <Group gap={4} wrap="nowrap">
            <IconUser size={16} />
            <Text size="sm">{me.data.username}</Text>
          </Group>
        )}
        <Anchor href="/logout" c="white" size="sm">
          <Group gap={4} wrap="nowrap">
            <IconLogout size={16} />
            Đăng xuất
          </Group>
        </Anchor>
      </Group>
    </Group>
  );
}

export default function App() {
  const location = useLocation();
  const navigate = useNavigate();
  const tab = currentTab(location.pathname);

  useEffect(() => {
    const route = TABS.find((item) => item.path === tab);
    document.title = route && route.path !== "/" ? `${route.label} · ${APP_TITLE}` : APP_TITLE;
  }, [tab]);

  return (
    <AppShell header={{ height: 60 }} padding="md">
      <AppShell.Header className="muse-header">
        <Header />
      </AppShell.Header>
      <AppShell.Main>
        <Paper className="muse-tabs" p={6} mb="md" radius="xl" shadow="xs">
          <Tabs
            value={tab}
            onChange={(value) => value && navigate(value)}
            variant="pills"
            radius="xl"
            keepMounted={false}
          >
            <Tabs.List>
              {TABS.map((item) => (
                <Tabs.Tab key={item.path} value={item.path} leftSection={<item.icon size={16} />}>
                  {item.label}
                </Tabs.Tab>
              ))}
            </Tabs.List>
          </Tabs>
        </Paper>
        <Suspense
          fallback={
            <Center h={200}>
              <Loader />
            </Center>
          }
        >
          <Routes>
            <Route path="/" element={<GeneratePage key="normal" />} />
            <Route path="/assets" element={<AssetsPage />} />
            <Route path="/accounts" element={<AccountsPage />} />
            <Route path="/proxies" element={<ProxiesPage />} />
            <Route path="/workers" element={<WorkersPage />} />
            <Route path="/settings" element={<SettingsPage />} />
            <Route path="*" element={<GeneratePage key="normal" />} />
          </Routes>
        </Suspense>
      </AppShell.Main>
    </AppShell>
  );
}
