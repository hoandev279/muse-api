import "@mantine/core/styles.css";
import "@mantine/notifications/styles.css";
import "@mantine/dates/styles.css";
import "./app.css";

import { MantineProvider, createTheme, type MantineColorsTuple } from "@mantine/core";
import { DatesProvider } from "@mantine/dates";
import { Notifications } from "@mantine/notifications";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import dayjs from "dayjs";
import "dayjs/locale/vi";
import { StrictMode } from "react";
import { createRoot } from "react-dom/client";
import { BrowserRouter } from "react-router-dom";

import App from "./App";
import { ApiError } from "./api";
import { LiveProvider } from "./live";

dayjs.locale("vi");

const queryClient = new QueryClient({
  defaultOptions: {
    queries: {
      // Dữ liệu đổi thì server báo qua WebSocket; không tự hỏi lại theo giờ.
      staleTime: 30_000,
      refetchOnWindowFocus: false,
      retry: (count, error) => !(error instanceof ApiError && error.status < 500) && count < 2,
    },
  },
});

// Tông tím "muse" để không lẫn với app Dola (xám + xanh dương).
const muse: MantineColorsTuple = [
  "#f6f0ff",
  "#ebe0ff",
  "#d4bfff",
  "#bb9bff",
  "#a57cfb",
  "#9466f5",
  "#8152ec",
  "#6d3fd6",
  "#5a32b3",
  "#462890",
];

const theme = createTheme({
  colors: { muse },
  primaryColor: "muse",
  primaryShade: 6,
  defaultRadius: "lg",
  fontFamily: "Inter, 'Segoe UI', system-ui, -apple-system, sans-serif",
});

createRoot(document.getElementById("root")!).render(
  <StrictMode>
    <MantineProvider theme={theme} defaultColorScheme="light">
      <DatesProvider settings={{ locale: "vi", firstDayOfWeek: 1 }}>
        <Notifications position="top-right" />
        <QueryClientProvider client={queryClient}>
          <BrowserRouter>
            <LiveProvider>
              <App />
            </LiveProvider>
          </BrowserRouter>
        </QueryClientProvider>
      </DatesProvider>
    </MantineProvider>
  </StrictMode>,
);
