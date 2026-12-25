import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState } from "react";
import { ApiError } from "../api/client";
import Icon from "../components/icons";
import { getWhatsAppGroups, sendTestToManagerGroup } from "../api/system";
import {
  getLimits,
  type LimitsSettings,
  setFxRate,
  setPrice,
  updateLimits,
} from "../api/limits";

const UNIT_LABELS: Record<string, string> = {
  per_1m_input: "1M входных токенов",
  per_1m_cached_input: "1M кэшированных",
  per_1m_output: "1M выходных",
  per_minute_audio: "минута аудио",
};

function kzt(usd: string | number, rate: string | null): string {
  if (!rate) return "—";
  return `${(Number(usd) * Number(rate)).toFixed(2)} ₸`;
}

/* Лестница пресетов как у прошлого вендора (docs/ui-reference/img/
 * settings-responses.png): 0/10/20/30/60 плюс свой вариант. Верхняя
 * граница совпадает с backend/app/schemas/limits.py. */
const DEBOUNCE_PRESETS = [0, 10, 20, 30, 60];
const DEBOUNCE_MAX = 60;

function DebounceField({
  value,
  onChange,
}: {
  value: number;
  onChange: (v: number) => void;
}) {
  // «Свой вариант» остаётся открытым, пока владелец печатает, даже если
  // набранное число совпало с пресетом.
  const [custom, setCustom] = useState(() => !DEBOUNCE_PRESETS.includes(value));
  return (
    <div className="limit-field debounce-field">
      <span>Задержка перед ответом</span>
      <div className="filter-chips">
        {DEBOUNCE_PRESETS.map((seconds) => (
          <button
            key={seconds}
            type="button"
            className={!custom && value === seconds ? "chip-btn active" : "chip-btn"}
            onClick={() => {
              setCustom(false);
              onChange(seconds);
            }}
          >
            {seconds === 0 ? "Без задержки" : `${seconds} сек`}
          </button>
        ))}
        <button
          type="button"
          className={custom ? "chip-btn active" : "chip-btn"}
          onClick={() => setCustom(true)}
        >
          Свой вариант
        </button>
      </div>
      {custom && (
        <input
          type="number"
          min={0}
          max={DEBOUNCE_MAX}
          aria-label="Задержка перед ответом, секунд"
          value={Number.isFinite(value) ? value : ""}
          onChange={(e) => onChange(Number(e.target.value))}
        />
      )}
      <div className="hint-row">
        <Icon name="info" size={15} />
        <span>
          Клиент часто пишет одну мысль несколькими сообщениями подряд. Бот ждёт
          указанное время после последнего из них и отвечает на все разом: это
          и естественнее для клиента, и дешевле — склейка оплачивается как один
          вопрос. «Без задержки» — ответ на первое же сообщение. Отсчёт
          начинается заново с каждым новым сообщением, но дольше двух минут бот
          не ждёт никогда. Файл, геолокация и просьба позвать менеджера уходят
          человеку сразу, не дожидаясь паузы.
        </span>
      </div>
    </div>
  );
}

function NumberField({
  label,
  hint,
  value,
  onChange,
  money,
  rate,
}: {
  label: string;
  hint?: string;
  value: number;
  onChange: (v: number) => void;
  money?: boolean;
  rate?: string | null;
}) {
  return (
    <label className="limit-field">
      <span>{label}</span>
      <input
        type="number"
        value={Number.isFinite(value) ? value : ""}
        onChange={(e) => onChange(Number(e.target.value))}
      />
      {money && rate && (
        <span className="muted">≈ ${(value / Number(rate)).toFixed(4)}</span>
      )}
      {hint && <span className="muted">{hint}</span>}
    </label>
  );
}

const TEST_GROUP_RESULT: Record<string, string> = {
  no_group: "Сначала выберите группу и сохраните настройки.",
  dry_run: "Включён режим приёмки: бот ничего не отправляет, и в группу тоже.",
  no_instance: "WhatsApp ещё не подключён.",
  already_queued: "Проверочное сообщение уже отправлено. Повторить можно через минуту.",
};

/* The managers do not use the panel, so requests for a person go to
 * their WhatsApp group. The list comes from GREEN-API and is loaded only
 * on demand: opening this page must not spend the owner's plan limits. */
function ManagerGroupSection({
  groupId,
  groupName,
  savedGroupId,
  onChange,
}: {
  groupId: string;
  groupName: string;
  savedGroupId: string;
  onChange: (id: string, name: string) => void;
}) {
  const groups = useQuery({
    queryKey: ["whatsapp-groups"],
    queryFn: getWhatsAppGroups,
    enabled: false,
    retry: false,
  });
  const test = useMutation({ mutationFn: sendTestToManagerGroup });
  const loaded = groups.data?.ok ? groups.data.items : [];
  const options =
    groupId && !loaded.some((g) => g.id === groupId)
      ? [{ id: groupId, name: groupName || groupId }, ...loaded]
      : loaded;
  const failed = groups.isError || groups.data?.ok === false;
  return (
    <section className="card">
      <h2>Группа администраторов</h2>
      <p className="muted">
        Когда клиенту нужен человек, бот пишет в эту группу WhatsApp: кто
        обратился, что спрашивает и почему бот не справился сам. Если
        администратор уже ответил клиенту с телефона, бот группу не беспокоит.
      </p>
      <label className="limit-field">
        <span>Куда писать</span>
        <select
          value={groupId}
          onChange={(e) =>
            onChange(
              e.target.value,
              options.find((g) => g.id === e.target.value)?.name ?? "",
            )
          }
        >
          <option value="">Никуда не писать</option>
          {options.map((g) => (
            <option key={g.id} value={g.id}>
              {g.name}
            </option>
          ))}
        </select>
        <span className="muted">
          В списке — группы, где состоит номер бота. Отвечать клиенту нужно в его
          личном чате: сообщения из группы бот не читает.
        </span>
      </label>
      <div className="filter-chips">
        <button
          type="button"
          disabled={groups.isFetching}
          onClick={() => void groups.refetch()}
        >
          {groups.isFetching ? "Загружаю…" : "Показать мои группы"}
        </button>
        <button
          type="button"
          disabled={test.isPending || !savedGroupId || groupId !== savedGroupId}
          title={
            groupId !== savedGroupId ? "Сначала сохраните настройки" : undefined
          }
          onClick={() => test.mutate()}
        >
          Отправить проверочное сообщение
        </button>
      </div>
      {failed && (
        <div className="error">
          Не удалось получить список групп. Проверьте подключение WhatsApp в
          разделе «Система».
        </div>
      )}
      {groups.data?.ok && loaded.length === 0 && (
        <p className="muted">Номер бота не состоит ни в одной группе.</p>
      )}
      {test.isError && <div className="error">Не удалось отправить</div>}
      {test.data && (
        <p className="muted">
          {test.data.queued
            ? "Отправляю — сообщение появится в группе через несколько секунд."
            : (TEST_GROUP_RESULT[test.data.reason ?? ""] ?? "Не отправлено.")}
        </p>
      )}
    </section>
  );
}

export default function LimitsPage() {
  const queryClient = useQueryClient();
  const limits = useQuery({ queryKey: ["limits"], queryFn: getLimits });
  const [form, setForm] = useState<LimitsSettings | null>(null);
  const [fx, setFx] = useState("");
  const [price, setPriceForm] = useState({ model: "", unit: "per_1m_input", value: "" });
  const [notice, setNotice] = useState<string | null>(null);

  useEffect(() => {
    if (limits.data && form === null) setForm(limits.data.settings);
  }, [limits.data, form]);

  const save = useMutation({
    mutationFn: (settings: LimitsSettings) => updateLimits(settings),
    onSuccess: (saved) => {
      // The server may answer with a warning (e.g. the alert number has
      // no WhatsApp): showing "Сохранено" over it would hide the one
      // thing the owner needs to act on.
      setNotice(
        saved.notice ??
          "Сохранено. Изменённые бюджеты применены и к текущему дню/месяцу.",
      );
      void queryClient.invalidateQueries({ queryKey: ["limits"] });
    },
  });
  const saveFx = useMutation({
    mutationFn: () => setFxRate(fx),
    onSuccess: () => {
      setFx("");
      void queryClient.invalidateQueries({ queryKey: ["limits"] });
    },
  });
  const savePrice = useMutation({
    mutationFn: () => setPrice(price.model, price.unit, price.value),
    onSuccess: () => {
      setPriceForm({ model: "", unit: "per_1m_input", value: "" });
      void queryClient.invalidateQueries({ queryKey: ["limits"] });
    },
  });

  if (limits.isError) return <div className="error">Не удалось загрузить лимиты</div>;
  if (limits.isPending || !form) return <div className="empty">Загрузка…</div>;
  const data = limits.data;
  const rate = data.usd_kzt_rate;
  const update = (patch: Partial<LimitsSettings>) =>
    setForm((prev) => (prev ? { ...prev, ...patch } : prev));
  const saveError =
    save.error instanceof ApiError ? save.error.message : save.error ? "Ошибка" : null;

  const day = data.ledgers.find((l) => l.scope === "global_day");
  const month = data.ledgers.find((l) => l.scope === "global_month");

  return (
    <div className="limits-page">
      <div className="plaque warn dry-run-note">
        <strong>Важно:</strong> DRY_RUN отключает только отправку сообщений в
        WhatsApp. Расходы на OpenAI при этом идут по-настоящему — их
        ограничивают лимиты на этой странице.
        {data.dry_run ? " Сейчас DRY_RUN включён." : " Сейчас DRY_RUN выключен."}
      </div>

      <div className="stat-cards">
        <div className="card stat">
          <span className="muted">Расход сегодня</span>
          <strong>{day ? kzt(day.spent_usd, rate) : "0 ₸"}</strong>
          <span className="muted">
            лимит{" "}
            {day ? kzt(day.limit_usd, rate) : `${data.settings.daily_ai_budget_kzt} ₸`}
            {day && Number(day.reserved_usd) > 0
              ? `, в резерве ${kzt(day.reserved_usd, rate)}`
              : ""}
          </span>
        </div>
        <div className="card stat">
          <span className="muted">Расход за месяц</span>
          <strong>{month ? kzt(month.spent_usd, rate) : "0 ₸"}</strong>
          <span className="muted">
            лимит{" "}
            {month
              ? kzt(month.limit_usd, rate)
              : `${data.settings.monthly_ai_budget_kzt} ₸`}
          </span>
        </div>
        <div className="card stat">
          <span className="muted">Курс USD/KZT</span>
          <strong>{rate ?? "не задан"}</strong>
          <span className="muted">
            {rate ? "задаётся вручную, журналируется" : "без курса AI не тратит деньги"}
          </span>
        </div>
      </div>

      <section className="card">
        <h2>Курс и цены моделей</h2>
        <p className="muted">
          Курс и цены — журналы: изменение действует с текущего момента,
          история расходов не пересчитывается. Периоды бюджета считаются по
          UTC.
        </p>
        <form
          className="inline-form"
          onSubmit={(e) => {
            e.preventDefault();
            if (fx) saveFx.mutate();
          }}
        >
          <label>
            Новый курс USD/KZT
            <input
              type="number"
              step="0.01"
              min="1"
              value={fx}
              onChange={(e) => setFx(e.target.value)}
              placeholder={rate ?? "например 512.30"}
            />
          </label>
          <button className="primary" disabled={!fx || saveFx.isPending}>
            Сохранить курс
          </button>
        </form>
        <table className="plain-table">
          <thead>
            <tr>
              <th>Модель</th>
              <th>Единица</th>
              <th>Цена, $</th>
              <th>Действует с</th>
            </tr>
          </thead>
          <tbody>
            {data.prices.length === 0 && (
              <tr>
                <td colSpan={4} className="muted">
                  Цены не заведены — выполните make seed-prices и сверьте с
                  актуальной страницей цен OpenAI
                </td>
              </tr>
            )}
            {data.prices.map((p) => (
              <tr key={`${p.model}-${p.unit}`}>
                <td>{p.model}</td>
                <td>{UNIT_LABELS[p.unit] ?? p.unit}</td>
                <td>{p.price_usd}</td>
                <td>{new Date(p.effective_from).toLocaleDateString("ru-RU")}</td>
              </tr>
            ))}
          </tbody>
        </table>
        <form
          className="inline-form"
          onSubmit={(e) => {
            e.preventDefault();
            if (price.model && price.value) savePrice.mutate();
          }}
        >
          <label>
            Модель
            <input
              value={price.model}
              onChange={(e) => setPriceForm({ ...price, model: e.target.value })}
              placeholder="gpt-5.6-luna"
            />
          </label>
          <label>
            Единица
            <select
              value={price.unit}
              onChange={(e) => setPriceForm({ ...price, unit: e.target.value })}
            >
              {Object.entries(UNIT_LABELS).map(([value, label]) => (
                <option key={value} value={value}>
                  {label}
                </option>
              ))}
            </select>
          </label>
          <label>
            Цена, $
            <input
              type="number"
              step="0.000001"
              min="0"
              value={price.value}
              onChange={(e) => setPriceForm({ ...price, value: e.target.value })}
            />
          </label>
          <button disabled={!price.model || !price.value || savePrice.isPending}>
            Обновить цену
          </button>
        </form>
      </section>

      <section className="card">
        <h2>Бюджеты (₸)</h2>
        <div className="limits-grid">
          <NumberField
            label="Дневной бюджет AI"
            value={form.daily_ai_budget_kzt}
            onChange={(v) => update({ daily_ai_budget_kzt: v })}
            money
            rate={rate}
          />
          <NumberField
            label="Месячный бюджет AI"
            value={form.monthly_ai_budget_kzt}
            onChange={(v) => update({ monthly_ai_budget_kzt: v })}
            money
            rate={rate}
          />
          <NumberField
            label="Лимит на один диалог"
            value={form.max_ai_cost_per_dialog_kzt}
            onChange={(v) => update({ max_ai_cost_per_dialog_kzt: v })}
            money
            rate={rate}
          />
          <NumberField
            label="Лимит на клиента в день"
            value={form.max_ai_cost_per_user_per_day_kzt}
            onChange={(v) => update({ max_ai_cost_per_user_per_day_kzt: v })}
            money
            rate={rate}
          />
        </div>
      </section>

      <section className="card">
        <h2>Контекст и поведение</h2>
        <DebounceField
          value={form.debounce_seconds}
          onChange={(v) => update({ debounce_seconds: v })}
        />
        <div className="limits-grid">
          <NumberField
            label="Макс. входных токенов"
            value={form.max_input_tokens}
            onChange={(v) => update({ max_input_tokens: v })}
          />
          <NumberField
            label="Макс. токенов ответа"
            value={form.max_output_tokens}
            onChange={(v) => update({ max_output_tokens: v })}
          />
          <NumberField
            label="Отсечка возраста, мин"
            hint="старше — не отвечаем, чат помечается"
            value={form.ai_max_message_age_minutes}
            onChange={(v) => update({ ai_max_message_age_minutes: v })}
          />
          <NumberField
            label="Сообщений от клиента в минуту"
            value={form.max_messages_per_user_per_minute}
            onChange={(v) => update({ max_messages_per_user_per_minute: v })}
          />
          <NumberField
            label="Сообщений от клиента в час"
            value={form.max_messages_per_user_per_hour}
            onChange={(v) => update({ max_messages_per_user_per_hour: v })}
          />
          <NumberField
            label="Спам: одинаковых подряд"
            value={form.spam_repeat_threshold}
            onChange={(v) => update({ spam_repeat_threshold: v })}
          />
          <NumberField
            label="Circuit breaker: ошибок подряд"
            value={form.circuit_breaker_failures}
            onChange={(v) => update({ circuit_breaker_failures: v })}
          />
          <NumberField
            label="Circuit breaker: пауза, мин"
            value={form.circuit_breaker_cooldown_minutes}
            onChange={(v) => update({ circuit_breaker_cooldown_minutes: v })}
          />
        </div>
      </section>

      <section className="card">
        <h2>Кэш ответов</h2>
        <label className="limit-field checkbox">
          <input
            type="checkbox"
            checked={form.semantic_cache_enabled}
            onChange={(e) => update({ semantic_cache_enabled: e.target.checked })}
          />
          <span>
            Включить семантический кэш (повторный одинаковый вопрос — ответ без
            модели; выключен по умолчанию)
          </span>
        </label>
        <div className="limits-grid">
          <NumberField
            label="TTL кэша, часов"
            value={form.semantic_cache_ttl_hours}
            onChange={(v) => update({ semantic_cache_ttl_hours: v })}
          />
          <label className="limit-field">
            <span>Разрешённые домены ссылок</span>
            <input
              value={form.allowed_link_domains.join(", ")}
              onChange={(e) =>
                update({
                  allowed_link_domains: e.target.value
                    .split(",")
                    .map((s) => s.trim())
                    .filter(Boolean),
                })
              }
              placeholder="go.2gis.com, 2gis.kz"
            />
            <span className="muted">ссылки на другие домены в ответах модели блокируются</span>
          </label>
        </div>
      </section>

      <section className="card">
        <h2>Медиа</h2>
        <label className="limit-field checkbox">
          <input
            type="checkbox"
            checked={form.transcription_enabled}
            onChange={(e) => update({ transcription_enabled: e.target.checked })}
          />
          <span>
            Распознавать голосовые сообщения (платно, по минутам аудио).
            Выключено — голосовые уходят менеджеру
          </span>
        </label>
        <label className="limit-field checkbox">
          <input
            type="checkbox"
            checked={form.vision_enabled}
            onChange={(e) => update({ vision_enabled: e.target.checked })}
          />
          <span>
            Распознавать фотографии (по умолчанию выключено). Фото с
            документами, картами и медицинскими снимками не отправляются в
            модель никогда, но фото без подписи распознать как документ
            невозможно — включайте осознанно
          </span>
        </label>
        <div className="limits-grid">
          <NumberField
            label="Макс. длина голосового, сек"
            value={form.max_audio_seconds}
            onChange={(v) => update({ max_audio_seconds: v })}
          />
          <NumberField
            label="Макс. размер аудио, МБ"
            value={form.max_audio_file_mb}
            onChange={(v) => update({ max_audio_file_mb: v })}
          />
          <NumberField
            label="Фото на диалог (за всё время)"
            value={form.max_images_per_dialog}
            onChange={(v) => update({ max_images_per_dialog: v })}
          />
          <NumberField
            label="Макс. размер фото, МБ"
            value={form.max_image_file_mb}
            onChange={(v) => update({ max_image_file_mb: v })}
          />
          <NumberField
            label="Хранить файлы, дней"
            value={form.media_retention_days}
            onChange={(v) => update({ media_retention_days: v })}
          />
          <label className="limit-field">
            <span>Термины для распознавания речи</span>
            <input
              value={form.transcription_terms}
              onChange={(e) => update({ transcription_terms: e.target.value })}
              placeholder="название центра, секции, улица"
            />
            <span className="muted">
              подсказка модели, чтобы правильно писала названия
            </span>
          </label>
        </div>
        <p className="muted">
          Документы, видео и GIF не читаются никогда — клиент получает шаблон, а
          чат помечается «требует внимания». Тексты распознавания остаются в
          истории после удаления самих файлов.
        </p>
        <NumberField
          label="Пауза между ответами о файлах, мин"
          value={form.media_reply_cooldown_minutes}
          onChange={(v) => update({ media_reply_cooldown_minutes: v })}
          hint="бот отвечает про файлы не чаще, чем раз в эти минуты на диалог: каждый такой ответ платный"
        />
      </section>

      <section className="card">
        <h2>Часовой пояс организации</h2>
        <p className="muted">
          По нему бот понимает «сегодня», «завтра» и «работаете ли вы сейчас».
        </p>
        <label className="limit-field">
          <span>Часовой пояс</span>
          <input
            value={form.organization_timezone}
            onChange={(e) => update({ organization_timezone: e.target.value })}
            placeholder="Asia/Almaty"
          />
          <span className="muted">
            Название пояса в международном формате, например Asia/Almaty. На
            деньги не влияет: сутки бюджета и отчёты считаются по всемирному
            времени UTC — при поясе Алматы дневной лимит обнуляется в 05:00.
          </span>
        </label>
      </section>

      <ManagerGroupSection
        groupId={form.manager_group_id}
        groupName={form.manager_group_name}
        savedGroupId={data.settings.manager_group_id}
        onChange={(id, name) =>
          update({ manager_group_id: id, manager_group_name: name })
        }
      />

      <section className="card">
        <h2>Оповещения в WhatsApp</h2>
        <p className="muted">
          Бот напишет вам сам, если исчерпан бюджет, пропала связь с WhatsApp,
          заканчивается место на диске или давно не делалась резервная копия.
        </p>
        <label className="limit-field">
          <span>Номер для оповещений</span>
          <input
            value={form.alert_phone}
            onChange={(e) => update({ alert_phone: e.target.value })}
            placeholder="+7 701 000 00 00"
          />
          <span className="muted">
            Пока поле пустое, бот никому не пишет — оповещения копятся в разделе
            «Система». Указав номер, вы разрешаете отправку на него: она работает
            и в режиме приёмки, когда ответы клиентам ещё не отправляются.
          </span>
        </label>
        <label className="limit-field checkbox">
          <input
            type="checkbox"
            checked={form.alerts_enabled}
            onChange={(e) => update({ alerts_enabled: e.target.checked })}
          />
          <span>Отправлять оповещения</span>
        </label>
        <div className="limit-grid">
          <NumberField
            label="Тревога при занятости диска, %"
            value={form.disk_alert_percent}
            onChange={(v) => update({ disk_alert_percent: v })}
          />
          <NumberField
            label="Тревога при очереди больше, сообщений"
            value={form.queue_alert_depth}
            onChange={(v) => update({ queue_alert_depth: v })}
          />
          <NumberField
            label="Тревога, если копии нет дольше, часов"
            value={form.backup_stale_hours}
            onChange={(v) => update({ backup_stale_hours: v })}
          />
        </div>
      </section>

      <section className="card">
        <h2>Поведение в WhatsApp</h2>
        <p className="muted">
          Возможности самого WhatsApp, не влияющие на расходы на ИИ.
        </p>
        <div className="limit-grid">
          <NumberField
            label="«Печатает…» перед ответом, мс"
            value={form.typing_time_ms}
            onChange={(v) => update({ typing_time_ms: v })}
            hint="0 — выключено. Не стоит лишних запросов, но задерживает ответ на это время (допустимо 1000–20000)"
          />
          <NumberField
            label="Тревога при очереди у провайдера, сообщений"
            value={form.provider_queue_alert_depth}
            onChange={(v) => update({ provider_queue_alert_depth: v })}
          />
        </div>
        <label className="limit-field checkbox">
          <input
            type="checkbox"
            checked={form.quote_customer_message}
            onChange={(e) => update({ quote_customer_message: e.target.checked })}
          />
          <span>Отвечать с цитатой сообщения клиента</span>
        </label>
        <label className="limit-field checkbox">
          <input
            type="checkbox"
            checked={form.link_preview_enabled}
            onChange={(e) => update({ link_preview_enabled: e.target.checked })}
          />
          <span>Показывать превью ссылок в ответах бота</span>
        </label>
      </section>

      <section className="card">
        <h2>Сроки хранения</h2>
        <p className="muted">
          Переписка, расходы и база знаний хранятся бессрочно. Здесь — служебные
          данные: копия сообщения внутри уведомления WhatsApp, технические
          журналы и следы доставки.
        </p>
        <div className="limit-grid">
          <NumberField
            label="Копия текста в уведомлении, дней"
            value={form.retention_raw_payload_days}
            onChange={(v) => update({ retention_raw_payload_days: v })}
            hint="сам текст остаётся в истории диалога; это вторая копия внутри служебных данных"
          />
          <NumberField
            label="Технические события, дней"
            value={form.retention_system_events_days}
            onChange={(v) => update({ retention_system_events_days: v })}
          />
          <NumberField
            label="Промахи по языку, дней"
            value={form.retention_faq_misses_days}
            onChange={(v) => update({ retention_faq_misses_days: v })}
          />
          <NumberField
            label="Журнал изменений, дней"
            value={form.retention_audit_log_days}
            onChange={(v) => update({ retention_audit_log_days: v })}
          />
          <NumberField
            label="Следы отправки и файлов, дней"
            value={form.retention_transport_days}
            onChange={(v) => update({ retention_transport_days: v })}
          />
        </div>
      </section>

      {notice && <div className="plaque warn">{notice}</div>}
      {saveError && <div className="error">{saveError}</div>}
      <div className="actions-row">
        <button className="primary" disabled={save.isPending} onClick={() => save.mutate(form)}>
          Сохранить лимиты
        </button>
      </div>
    </div>
  );
}
