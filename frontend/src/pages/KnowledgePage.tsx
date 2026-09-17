import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";
import {
  createDocument,
  deleteDocument,
  type DocStatus,
  generateSearchName,
  getDocument,
  type KbDocument,
  type KbLang,
  type KbSection,
  listDocuments,
  searchPreview,
  type SearchResult,
  updateDocument,
} from "../api/kb";
import { ApiError } from "../api/client";
import { plural } from "../components/charts";
import Icon from "../components/icons";

/* Both halves of the knowledge base are the same kind of record now — a
 * name and a text — so this page is one list, one drawer and one set of
 * mutations, switched by `section`. What differs is HOW the bot uses a
 * record, and that is exactly what the hint row above each list says.
 * Layout follows docs/ui-reference/img/kb-record-editor.png. */

/** Mirrors kb_routing.CATALOGUE_SOFT_LIMIT on the server: past this the
 *  catalogue of names stops being cheap to read before every answer. */
const CATALOGUE_SOFT_LIMIT = 50;
/** kb_routing.MAX_CATALOGUE_ENTRIES: past this the server stops reading
 *  the catalogue at all and «Вопрос — ответ» goes unused — a cliff, not
 *  a slope, so the warning has to say it out loud. */
const CATALOGUE_HARD_LIMIT = 60;

interface SectionMeta {
  tab: string;
  editTitle: string;
  newTitle: string;
  /** The ⓘ line above the list — the only explanation of what the
   *  section IS, always visible and never a tooltip. */
  hint: string;
  /** One line under the section picker inside a record. */
  pick: string;
  searchPlaceholder: string;
  emptyText: string;
  titlePlaceholder: string;
  bodyPlaceholder: string;
}

const SECTIONS: Record<KbSection, SectionMeta> = {
  qa: {
    tab: "Вопрос — ответ",
    editTitle: "Редактировать Вопрос-ответ",
    newTitle: "Новый Вопрос-ответ",
    hint: "Пары «вопрос клиента — ответ». Самый быстрый и точный раздел: бот выбирает нужную запись по её названию, не перечитывая тексты. Оптимально до 50 записей — дальше каждый ответ бота заметно дорожает.",
    pick: "Бот выбирает запись по названию и отвечает её содержанием целиком.",
    searchPlaceholder: "Найти запись…",
    emptyText: "Записей пока нет. Нажмите «Добавить».",
    titlePlaceholder: "Информация об организации",
    bodyPlaceholder: "Что бот должен ответить по этой теме",
  },
  document: {
    tab: "Документы",
    editTitle: "Редактировать документ",
    newTitle: "Новый документ",
    hint: "Большие тексты: регламенты, инструкции, статьи. Бот находит в них нужный фрагмент и пересказывает его. Для больших объёмов информации.",
    pick: "Бот сам находит нужное место в длинном тексте и пересказывает его.",
    searchPlaceholder: "Найти документ…",
    emptyText: "Документов пока нет. Нажмите «Добавить».",
    titlePlaceholder: "Правила посещения",
    bodyPlaceholder: "Текст документа целиком",
  },
};

const SECTION_ORDER: KbSection[] = ["qa", "document"];

const LANGUAGE_NAMES: Record<KbLang, string> = {
  ru: "Русский",
  kk: "Қазақша",
  en: "English",
};

/* «Вопрос — ответ» is never prepared in the background: the bot can use
 * such a record the moment it is switched on. A long text has to be read
 * through first, and that takes a minute — so only there does a state
 * other than on/off mean anything. */
const READY_STATES: Record<string, { label: string; tone: string }> = {
  indexed: { label: "Бот это знает", tone: "ok" },
  pending: { label: "Бот читает, обычно 1–2 минуты", tone: "warn" },
  not_indexed: { label: "Бот это не использует", tone: "muted" },
  failed: { label: "Не получилось прочитать", tone: "danger" },
};

const SWITCHED_OFF = { label: "Выключено — бот это не использует", tone: "muted" };

interface Usable {
  section: KbSection;
  status: DocStatus;
  is_searchable: boolean;
  index_state: string;
}

/** «Вопрос — ответ» reaches the bot on `status` alone — the server puts
 *  such entries in the catalogue without looking at `is_searchable`, so
 *  reading that flag here would show «Выключено» over a record the bot
 *  is happily answering with. */
function isOn(doc: Usable): boolean {
  return doc.section === "qa"
    ? doc.status === "active"
    : doc.status === "active" && doc.is_searchable;
}

function stateOf(doc: Usable): { label: string; tone: string } {
  if (!isOn(doc)) return SWITCHED_OFF;
  if (doc.section === "qa") return { label: "Бот это знает", tone: "ok" };
  return READY_STATES[doc.index_state] ?? READY_STATES.not_indexed;
}

function errorText(error: unknown): string | null {
  if (error instanceof ApiError) return error.message;
  return error ? "Не удалось выполнить действие" : null;
}

/* ------------------------------ shared bits ----------------------------- */

function Toggle({
  checked,
  onChange,
  disabled,
  title,
}: {
  checked: boolean;
  onChange: (value: boolean) => void;
  disabled?: boolean;
  title?: string;
}) {
  return (
    <button
      type="button"
      className={checked ? "switch on" : "switch"}
      disabled={disabled}
      title={title}
      aria-pressed={checked}
      onClick={(e) => {
        e.stopPropagation();
        onChange(!checked);
      }}
    >
      <span className="knob" />
    </button>
  );
}

function RowMenu({ items }: { items: { label: string; danger?: boolean; run: () => void }[] }) {
  const [open, setOpen] = useState(false);
  return (
    <div className="row-menu" onClick={(e) => e.stopPropagation()}>
      <button type="button" className="icon-btn" onClick={() => setOpen((v) => !v)} title="Ещё">
        ⋮
      </button>
      {open && (
        <>
          <div className="menu-backdrop" onClick={() => setOpen(false)} />
          <div className="menu">
            {items.map((item) => (
              <button
                key={item.label}
                type="button"
                className={item.danger ? "danger" : ""}
                onClick={() => {
                  setOpen(false);
                  item.run();
                }}
              >
                {item.label}
              </button>
            ))}
          </div>
        </>
      )}
    </div>
  );
}

/* ----------------------------- record drawer ---------------------------- */

interface RecordForm {
  title: string;
  searchName: string;
  body: string;
  section: KbSection;
  active: boolean;
}

/** One editor for both sections: the fields are identical, only the
 *  wording around them changes. `id === null` means "create". */
function RecordDrawer({
  id,
  section,
  onClose,
  onCreated,
}: {
  id: number | null;
  section: KbSection;
  onClose: () => void;
  onCreated: (created: { id: number; section: KbSection }) => void;
}) {
  const queryClient = useQueryClient();
  const isNew = id === null;
  const doc = useQuery({
    queryKey: ["kb-doc", id],
    queryFn: () => getDocument(id as number),
    enabled: !isNew,
  });

  const [form, setForm] = useState<RecordForm>({
    title: "",
    searchName: "",
    body: "",
    section,
    active: false,
  });
  // Loaded once: refetches must not overwrite what the owner is typing.
  const [loaded, setLoaded] = useState(isNew);
  const [note, setNote] = useState<string | null>(null);

  useEffect(() => {
    if (!doc.data || loaded) return;
    setForm({
      title: doc.data.title,
      searchName: doc.data.search_name ?? "",
      body: doc.data.body,
      section: doc.data.section,
      active: isOn(doc.data),
    });
    setLoaded(true);
  }, [doc.data, loaded]);

  const current = doc.data ?? null;
  const patch = (next: Partial<RecordForm>) => {
    setNote(null);
    setForm((f) => ({ ...f, ...next }));
  };

  const save = useMutation({
    mutationFn: () => {
      const title = form.title.trim();
      const searchName = form.searchName.trim() || null;
      // An imported record may sit in «архив»; switching it off here must
      // not quietly un-archive it.
      const status: DocStatus = form.active
        ? "active"
        : current?.status === "archived"
          ? "archived"
          : "draft";
      if (isNew || !current) {
        return createDocument({
          title,
          search_name: searchName,
          section: form.section,
          body: form.body,
          status,
          is_searchable: form.active,
        });
      }
      // Only what actually changed. Re-sending an untouched `body` bumps
      // the version and makes the worker buy embeddings again for text
      // nobody edited — that is real money.
      const diff: Parameters<typeof updateDocument>[1] = {};
      if (title !== current.title) diff.title = title;
      if (searchName !== (current.search_name ?? null)) diff.search_name = searchName;
      if (form.section !== current.section) diff.section = form.section;
      if (form.body !== current.body) diff.body = form.body;
      if (status !== current.status) diff.status = status;
      if (form.active !== current.is_searchable) diff.is_searchable = form.active;
      return updateDocument(current.id, diff);
    },
    onSuccess: (saved) => {
      queryClient.setQueryData(["kb-doc", saved.id], saved);
      void queryClient.invalidateQueries({ queryKey: ["kb-docs"] });
      if (isNew) {
        onCreated({ id: saved.id, section: saved.section });
        return;
      }
      setForm({
        title: saved.title,
        searchName: saved.search_name ?? "",
        body: saved.body,
        section: saved.section,
        active: isOn(saved),
      });
      setNote("Сохранено.");
    },
  });

  const suggest = useMutation({
    mutationFn: () => generateSearchName(current?.id as number),
    onSuccess: (result) => {
      queryClient.setQueryData(["kb-doc", result.item.id], result.item);
      void queryClient.invalidateQueries({ queryKey: ["kb-docs"] });
      setForm((f) => ({ ...f, searchName: result.item.search_name ?? "" }));
      setNote(`Название подобрано — ≈ ${result.cost_kzt} ₸.`);
    },
  });

  const meta = SECTIONS[form.section];
  const dirty = isNew
    ? Boolean(form.title.trim() || form.body.trim() || form.searchName.trim())
    : current !== null &&
      (form.title !== current.title ||
        (form.searchName.trim() || null) !== (current.search_name ?? null) ||
        form.body !== current.body ||
        form.section !== current.section ||
        form.active !== isOn(current));

  function close() {
    if (dirty && !confirm("Правки не сохранены. Закрыть и потерять их?")) return;
    onClose();
  }

  if (!isNew && doc.isError) {
    return (
      <div className="drawer">
        <header className="drawer-head">
          <button type="button" className="icon-btn" onClick={onClose} title="Закрыть">
            ‹
          </button>
          <h2>Запись</h2>
        </header>
        <div className="drawer-body">
          <div className="error">
            {errorText(doc.error) ?? "Запись не найдена"}{" "}
            <button onClick={() => void doc.refetch()}>Повторить</button>
          </div>
        </div>
      </div>
    );
  }
  if (!isNew && !current) {
    return (
      <div className="drawer">
        <header className="drawer-head">
          <button type="button" className="icon-btn" onClick={onClose} title="Закрыть">
            ‹
          </button>
          <h2>Запись</h2>
        </header>
        <div className="drawer-body">
          <p className="muted">Загрузка…</p>
        </div>
      </div>
    );
  }

  const state = current ? stateOf({ ...current, section: form.section }) : null;
  const failure = errorText(save.error) ?? errorText(suggest.error);
  // The model writes the name from the SAVED title and text, so offering
  // the button over unsaved edits would silently ignore them.
  const suggestBlocked = isNew
    ? "Сначала сохраните запись — название подбирается по её тексту"
    : dirty
      ? "Сначала сохраните правки — название подбирается по сохранённому тексту"
      : "Подобрать английское название (платно)";

  return (
    <div className="drawer">
      <header className="drawer-head">
        <button type="button" className="icon-btn" onClick={close} title="Закрыть">
          ‹
        </button>
        <h2>{isNew ? meta.newTitle : meta.editTitle}</h2>
        <div className="switch-card">
          <span>Использовать</span>
          <Toggle checked={form.active} onChange={(v) => patch({ active: v })} />
        </div>
      </header>

      <div className="drawer-body">
        <div className="field-group">
          <label htmlFor="kb-title">Название</label>
          <input
            id="kb-title"
            value={form.title}
            placeholder={meta.titlePlaceholder}
            onChange={(e) => patch({ title: e.target.value })}
          />

          <label htmlFor="kb-search-name">Название для поиска</label>
          <div className="field-action">
            <input
              id="kb-search-name"
              value={form.searchName}
              placeholder="Information about the organization"
              onChange={(e) => patch({ searchName: e.target.value })}
            />
            <button
              type="button"
              className="icon-btn"
              title={suggestBlocked}
              aria-label="Подобрать название для поиска"
              disabled={isNew || dirty || suggest.isPending}
              onClick={() => suggest.mutate()}
            >
              <Icon name="refresh" size={16} className={suggest.isPending ? "spin" : undefined} />
            </button>
          </div>
          <p className="field-hint">
            Английское название. По нему бот находит нужную запись — клиент его не видит.
          </p>

          <label htmlFor="kb-body">Содержание</label>
          <textarea
            id="kb-body"
            rows={16}
            value={form.body}
            placeholder={meta.bodyPlaceholder}
            onChange={(e) => patch({ body: e.target.value })}
          />

          <div className="field-label">Раздел</div>
          <div className="segmented">
            {SECTION_ORDER.map((code) => (
              <button
                key={code}
                type="button"
                className={form.section === code ? "active" : ""}
                onClick={() => patch({ section: code })}
              >
                {SECTIONS[code].tab}
              </button>
            ))}
          </div>
          <p className="field-hint">{meta.pick}</p>
          {current && form.section !== current.section && (
            <div className="plaque info">
              После сохранения запись переедет в раздел «{meta.tab}».
            </div>
          )}
        </div>

        {state && !dirty && <p className={`field-hint state-${state.tone}`}>{state.label}</p>}
        {/* The stored reason is a raw technical message — it stays in the
            tooltip for diagnostics, while the owner reads plain Russian. */}
        {current?.index_error && form.section === "document" && (
          <div className="error" title={current.index_error}>
            Бот не смог прочитать этот текст. Попробуйте сохранить его ещё раз; если не
            поможет — разбейте на несколько документов покороче.
          </div>
        )}
        {note && <div className="plaque ok-plaque">{note}</div>}
        {failure && <div className="error">{failure}</div>}
      </div>

      <footer className="drawer-foot">
        <button type="button" onClick={close}>
          Отменить
        </button>
        <button
          className="primary"
          disabled={!dirty || save.isPending || !form.title.trim() || !form.body.trim()}
          onClick={() => save.mutate()}
        >
          {save.isPending ? "Сохраняю…" : "Сохранить"}
        </button>
      </footer>
    </div>
  );
}

/* -------------------------------- lists --------------------------------- */

function RecordList({
  section,
  query,
  catalogueSize,
  onQuery,
  onOpen,
  onCreate,
}: {
  section: KbSection;
  query: string;
  /** Everything the bot looks through before each answer: switched-on
   *  «Вопрос — ответ» plus «Документы» it has already read. */
  catalogueSize: number;
  onQuery: (value: string) => void;
  onOpen: (id: number) => void;
  onCreate: () => void;
}) {
  const queryClient = useQueryClient();
  const docs = useQuery({
    queryKey: ["kb-docs", section],
    queryFn: () => listDocuments({ section }),
  });
  const meta = SECTIONS[section];

  const refresh = () => queryClient.invalidateQueries({ queryKey: ["kb-docs"] });
  // One switch, not two: "the bot uses this" means active AND searchable
  // — the old pair of controls made people think the page was broken.
  const toggle = useMutation({
    mutationFn: ({ id, value }: { id: number; value: boolean }) =>
      updateDocument(id, { status: value ? "active" : "draft", is_searchable: value }),
    onSuccess: () => void refresh(),
  });
  const remove = useMutation({
    mutationFn: deleteDocument,
    onSuccess: () => void refresh(),
  });

  const items: KbDocument[] = useMemo(() => docs.data?.items ?? [], [docs.data]);
  const filtered = useMemo(() => {
    const needle = query.trim().toLowerCase();
    if (!needle) return items;
    return items.filter((d) =>
      `${d.title} ${d.search_name ?? ""}`.toLowerCase().includes(needle),
    );
  }, [items, query]);
  const activeCount = items.filter(isOn).length;
  const overHardLimit = catalogueSize > CATALOGUE_HARD_LIMIT;

  return (
    <>
      <div className="hint-row">
        <Icon name="info" size={15} />
        {meta.hint}
      </div>

      {section === "qa" && (activeCount >= CATALOGUE_SOFT_LIMIT || overHardLimit) && (
        <div className={overHardLimit ? "plaque danger kb-overflow" : "plaque warn kb-overflow"}>
          <strong>Включённых записей: {activeCount}.</strong> Перед каждым ответом бот
          просматривает весь список названий, поэтому чем он длиннее, тем дороже обходится
          каждый ответ и тем легче боту ошибиться с выбором. Оптимально до{" "}
          {CATALOGUE_SOFT_LIMIT}: длинные тексты лучше перенести в «Документы», а лишние
          записи выключить.
          {overHardLimit && (
            <>
              {" "}
              <strong>
                Сейчас вместе с «Документами» их {catalogueSize} — больше{" "}
                {CATALOGUE_HARD_LIMIT}, и бот перестаёт пользоваться разделом «Вопрос — ответ»
                совсем.
              </strong>{" "}
              Выключите лишнее, чтобы он снова заработал.
            </>
          )}
        </div>
      )}

      <div className="toolbar">
        <button className="primary" onClick={onCreate}>
          + Добавить
        </button>
        <div className="search-row">
          <Icon name="search" size={15} className="search-icon" />
          <input
            value={query}
            onChange={(e) => onQuery(e.target.value)}
            placeholder={meta.searchPlaceholder}
          />
        </div>
      </div>

      {errorText(toggle.error) && <div className="error">{errorText(toggle.error)}</div>}
      {errorText(remove.error) && <div className="error">{errorText(remove.error)}</div>}

      {docs.isPending && <p className="muted">Загрузка…</p>}
      {docs.isError && (
        <div className="error">
          {errorText(docs.error) ?? "Не удалось загрузить список."}{" "}
          <button onClick={() => void docs.refetch()}>Повторить</button>
        </div>
      )}

      {!docs.isPending && !docs.isError && (
        <div className="list">
          {filtered.map((doc) => {
            const state = stateOf(doc);
            return (
              <div key={doc.id} className="list-row" onClick={() => onOpen(doc.id)}>
                <div className="list-main">
                  <strong>{doc.title}</strong>
                  <span className="muted">
                    {doc.search_name || "Название для поиска не задано"}
                  </span>
                </div>
                <span className={`list-state state-${state.tone}`}>{state.label}</span>
                <Toggle
                  checked={isOn(doc)}
                  title="Бот использует эту запись"
                  onChange={(value) => toggle.mutate({ id: doc.id, value })}
                />
                <RowMenu
                  items={[
                    { label: "Открыть", run: () => onOpen(doc.id) },
                    {
                      label: "Удалить",
                      danger: true,
                      run: () => {
                        if (confirm(`Удалить «${doc.title}»? Это необратимо.`))
                          remove.mutate(doc.id);
                      },
                    },
                  ]}
                />
              </div>
            );
          })}
          {filtered.length === 0 && (
            <p className="empty">{query ? "Ничего не найдено." : meta.emptyText}</p>
          )}
        </div>
      )}
    </>
  );
}

/* --------------------------- check-the-bot panel ------------------------ */

function CheckDrawer({ onClose }: { onClose: () => void }) {
  const [query, setQuery] = useState("");
  const [result, setResult] = useState<SearchResult | null>(null);
  const run = useMutation({ mutationFn: searchPreview, onSuccess: setResult });

  return (
    <div className="drawer narrow-drawer">
      <header className="drawer-head">
        <button type="button" className="icon-btn" onClick={onClose} title="Закрыть">
          ‹
        </button>
        <h2>Проверить бота</h2>
      </header>
      <div className="drawer-body">
        <p className="muted">
          Напишите так, как написал бы клиент, — покажу, какие «Документы» бот найдёт по этому
          вопросу. Записи раздела «Вопрос — ответ» бот выбирает по названию уже в момент
          ответа, и сам ответ здесь не сочиняется: для полной проверки есть «Песочница» в
          разделе «Агент».
        </p>
        <form
          className="inline-form"
          onSubmit={(e) => {
            e.preventDefault();
            if (query.trim()) run.mutate(query.trim());
          }}
        >
          <input
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            placeholder="Где вы находитесь?"
          />
          <button className="primary" disabled={run.isPending}>
            {run.isPending ? "Ищу…" : "Проверить"}
          </button>
        </form>
        {errorText(run.error) && <div className="error">{errorText(run.error)}</div>}

        {result && (
          <div className="check-result">
            <p className="muted">
              Клиент написал на языке:{" "}
              <strong>{LANGUAGE_NAMES[result.detected_language] ?? result.detected_language}</strong>
            </p>
            {result.hits.length > 0 ? (
              <div className="plaque ok-plaque">
                <strong>Бот обопрётся на:</strong>{" "}
                {[...new Set(result.hits.map((h) => h.title))].join(", ")}
              </div>
            ) : (
              <div className="plaque info">
                Подходящего текста в «Документах» не нашлось. Если и в «Вопрос — ответ» нет
                записи с близким названием, вопрос уйдёт менеджеру.
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  );
}

/* -------------------------------- page ---------------------------------- */

export default function KnowledgePage() {
  const [params, setParams] = useSearchParams();
  const tab: KbSection = params.get("tab") === "document" ? "document" : "qa";
  const rawId = params.get("id");
  const openId = rawId && /^[0-9]+$/.test(rawId) ? Number(rawId) : null;
  const creating = params.get("new") === "1";
  const checking = params.get("check") === "1";
  const [query, setQuery] = useState("");

  const qa = useQuery({
    queryKey: ["kb-docs", "qa"],
    queryFn: () => listDocuments({ section: "qa" }),
  });
  const documents = useQuery({
    queryKey: ["kb-docs", "document"],
    queryFn: () => listDocuments({ section: "document" }),
  });

  function go(next: Partial<{ tab: KbSection; id: number | null; create: boolean; check: boolean }>) {
    const updated = new URLSearchParams(params);
    if (next.tab) {
      updated.set("tab", next.tab);
      updated.delete("id");
      updated.delete("new");
      // The other section is a different list; carrying the old needle
      // over would greet the owner with «Ничего не найдено».
      if (next.tab !== tab) setQuery("");
    }
    if (next.id !== undefined) {
      updated.delete("new");
      if (next.id === null) updated.delete("id");
      else updated.set("id", String(next.id));
    }
    if (next.create !== undefined) {
      updated.delete("id");
      if (next.create) updated.set("new", "1");
      else updated.delete("new");
    }
    if (next.check !== undefined) {
      if (next.check) updated.set("check", "1");
      else updated.delete("check");
    }
    setParams(updated, { replace: false });
  }

  const qaItems = qa.data?.items ?? [];
  const docItems = documents.data?.items ?? [];
  const qaOff = qaItems.filter((d) => !isOn(d)).length;
  const preparing = docItems.filter((d) => isOn(d) && d.index_state === "pending").length;
  // What the bot actually looks through before an answer — the same
  // condition the server uses to build the catalogue.
  const catalogueSize =
    qaItems.filter(isOn).length +
    docItems.filter((d) => isOn(d) && d.index_state === "indexed").length;

  return (
    <div className="kb-page">
      <section className="card">
        <div className="tabs">
          <button className={tab === "qa" ? "tab active" : "tab"} onClick={() => go({ tab: "qa" })}>
            {SECTIONS.qa.tab} <span className="tab-count">{qaItems.length}</span>
            {qaOff > 0 && (
              <span className="chip">
                {qaOff} {plural(qaOff, "выключена", "выключены", "выключены")}
              </span>
            )}
          </button>
          <button
            className={tab === "document" ? "tab active" : "tab"}
            onClick={() => go({ tab: "document" })}
          >
            {SECTIONS.document.tab} <span className="tab-count">{docItems.length}</span>
            {preparing > 0 && (
              <span className="chip warn">
                {preparing} {plural(preparing, "готовится", "готовятся", "готовятся")}
              </span>
            )}
          </button>
        </div>

        <RecordList
          key={tab}
          section={tab}
          query={query}
          catalogueSize={catalogueSize}
          onQuery={setQuery}
          onOpen={(id) => go({ id })}
          onCreate={() => go({ create: true })}
        />
      </section>

      {(creating || openId !== null) && (
        <RecordDrawer
          key={creating ? `new-${tab}` : `doc-${openId}`}
          id={creating ? null : openId}
          section={tab}
          onClose={() => go({ id: null, create: false })}
          onCreated={(created) => go({ tab: created.section, id: created.id })}
        />
      )}

      <button type="button" className="side-tab" onClick={() => go({ check: true })}>
        Проверить бота
      </button>
      {checking && <CheckDrawer onClose={() => go({ check: false })} />}
    </div>
  );
}
