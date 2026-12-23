globalThis.__AUTO_MAS_PLUGIN_MODULE__ = (function () {
  const { vue, antd, ui, icons } = globalThis.__AUTO_MAS_HOST__
  const { computed, defineComponent, h, onMounted, ref } = vue

  const STATUS_TONE = {
    normal: 'neutral',
    reminding: 'warning',
    completed: 'success',
    muted: 'neutral',
    expired: 'error',
  }
  const UTC8_OFFSET_MS = 8 * 60 * 60 * 1000
  const DAY_MS = 24 * 60 * 60 * 1000
  const DEFAULT_CARD_DAYS = 30

  function todayUtc8Parts() {
    const now = new Date(Date.now() + UTC8_OFFSET_MS)
    return {
      year: now.getUTCFullYear(),
      month: now.getUTCMonth() + 1,
      day: now.getUTCDate(),
    }
  }

  function todayUtcMs() {
    const today = todayUtc8Parts()
    return Date.UTC(today.year, today.month - 1, today.day)
  }

  function daysInMonth(year, month) {
    return new Date(Date.UTC(year, month, 0)).getUTCDate()
  }

  function formatYmd(year, month, day) {
    const mm = String(month).padStart(2, '0')
    const dd = String(day).padStart(2, '0')
    return `${year}-${mm}-${dd}`
  }

  function todayIso() {
    const today = todayUtc8Parts()
    return formatYmd(today.year, today.month, today.day)
  }

  function shiftMonth(year, month, delta) {
    const total = year * 12 + (month - 1) + delta
    return { year: Math.floor(total / 12), month: (total % 12) + 1 }
  }

  function effectiveRefreshYmd(year, month, refreshDay) {
    const clamped = Math.min(refreshDay, daysInMonth(year, month))
    return { year, month, day: clamped, iso: formatYmd(year, month, clamped) }
  }

  function parseYmdParts(iso) {
    if (typeof iso !== 'string') return null
    const match = /^(\d{4})-(\d{2})-(\d{2})$/.exec(iso.trim())
    if (!match) return null
    const year = Number(match[1])
    const month = Number(match[2])
    const day = Number(match[3])
    const utc = Date.UTC(year, month - 1, day)
    const dt = new Date(utc)
    if (dt.getUTCFullYear() !== year || dt.getUTCMonth() + 1 !== month || dt.getUTCDate() !== day) {
      return null
    }
    return { year, month, day, utc }
  }

  function parseYmdUtc(iso) {
    return parseYmdParts(iso)?.utc ?? null
  }

  function utcMsToIso(utcMs) {
    return new Date(utcMs).toISOString().slice(0, 10)
  }

  function addDaysFromToday(days) {
    return utcMsToIso(todayUtcMs() + days * DAY_MS)
  }

  function refreshDayToPickerDate(refreshDay) {
    const today = todayUtc8Parts()
    const clampedDay = Math.min(31, Math.max(1, Number(refreshDay) || 1))
    // 优先落在当前月；若当月不足 31 天则切到下月（相邻月必为 31 天），保证 1-31 号均可直接在日历点选
    const target =
      daysInMonth(today.year, today.month) === 31
        ? { year: today.year, month: today.month }
        : shiftMonth(today.year, today.month, 1)
    return formatYmd(target.year, target.month, clampedDay)
  }

  function extractIsoDate(value) {
    return typeof value === 'string' ? value : value?.format?.('YYYY-MM-DD') || ''
  }

  function previewCycle(modal) {
    const today = todayUtc8Parts()
    const todayUtc = Date.UTC(today.year, today.month - 1, today.day)

    if (modal.cycleType === 'monthly_card') {
      const expireUtc = parseYmdUtc(modal.expireDate)
      if (expireUtc === null) return null
      const remaining = Math.round((expireUtc - todayUtc) / DAY_MS)
      return { expireDate: utcMsToIso(expireUtc), remaining, overdue: Math.abs(remaining) }
    }

    if (modal.cycleType === 'interval') {
      const days = modal.intervalDays
      if (typeof days !== 'number' || !Number.isInteger(days) || days < 1 || days > 3650) {
        return null
      }
      const anchorUtc = parseYmdUtc(modal.startDate) ?? todayUtc
      const spanMs = days * DAY_MS
      const index = Math.floor((todayUtc - anchorUtc) / spanMs)
      const startUtc = anchorUtc + index * spanMs
      const nextUtc = startUtc + spanMs
      const remaining = Math.round((nextUtc - todayUtc) / DAY_MS)
      return { start: utcMsToIso(startUtc), next: utcMsToIso(nextUtc), remaining }
    }

    const refreshDay = modal.refreshDay
    if (typeof refreshDay !== 'number' || !Number.isInteger(refreshDay) || refreshDay < 1 || refreshDay > 31) {
      return null
    }
    const thisMonth = effectiveRefreshYmd(today.year, today.month, refreshDay)
    const thisMonthUtc = Date.UTC(thisMonth.year, thisMonth.month - 1, thisMonth.day)

    let start
    let next
    if (todayUtc >= thisMonthUtc) {
      start = thisMonth
      const nm = shiftMonth(today.year, today.month, 1)
      next = effectiveRefreshYmd(nm.year, nm.month, refreshDay)
    } else {
      const pm = shiftMonth(today.year, today.month, -1)
      start = effectiveRefreshYmd(pm.year, pm.month, refreshDay)
      next = thisMonth
    }
    const nextUtc = Date.UTC(next.year, next.month - 1, next.day)
    const remaining = Math.round((nextUtc - todayUtc) / DAY_MS)
    return { start: start.iso, next: next.iso, remaining }
  }

  return defineComponent({
    name: 'PeriodicEventOverview',
    props: {
      panel: { type: Object, required: true },
    },
    setup(props) {
      const panel = props.panel
      const t = (key, params) => panel.t(key, params)

      const loading = ref(true)
      const loadError = ref('')
      const state = ref(null)
      const busy = ref(false)
      const checking = ref(false)
      const testing = ref(false)
      const gameModal = ref({ open: false, mode: 'add', uid: '', name: '' })
      const eventModal = ref({
        open: false,
        mode: 'add',
        gameUid: '',
        uid: '',
        name: '',
        cycleType: 'monthly',
        refreshDay: 1,
        refreshDate: '',
        intervalDays: 7,
        startDate: '',
        remainingDays: DEFAULT_CARD_DAYS,
        expireDate: '',
        remainingDaysChanged: false,
        remindEnabled: true,
        note: '',
      })

      async function load() {
        loading.value = true
        loadError.value = ''
        try {
          const result = await panel.request('GET', '/state')
          if (!result.ok || result.data?.code !== 200) {
            throw new Error(result.data?.message || t('loadFailed'))
          }
          state.value = result.data.data
        } catch (error) {
          loadError.value = String(error?.message || error || t('loadFailed'))
        } finally {
          loading.value = false
        }
      }

      async function post(path, body) {
        const result = await panel.request('POST', path, body)
        if (!result.ok || result.data?.code !== 200) {
          throw new Error(result.data?.message || t('loadFailed'))
        }
        return result.data
      }

      async function run(path, body, okKey) {
        busy.value = true
        try {
          const res = await post(path, body)
          panel.notify('success', okKey ? t(okKey) : res.message || t('saved'))
          await load()
          return true
        } catch (error) {
          panel.notify('error', String(error?.message || error))
          return false
        } finally {
          busy.value = false
        }
      }

      const toggleEnabled = checked => void run('/settings', { enabled: checked }, 'saved')
      const changeTime = value => {
        const clock = typeof value === 'string' ? value : value?.format?.('HH:mm')
        if (clock) void run('/settings', { notifyTime: clock }, 'saved')
      }

      async function sendTestNotification() {
        testing.value = true
        try {
          await post('/test-notification')
          panel.notify('success', t('check.testSent'))
        } catch (error) {
          panel.notify('error', String(error?.message || error))
        } finally {
          testing.value = false
        }
      }

      async function checkNow() {
        checking.value = true
        try {
          const data = (await post('/check-now')).data
          const severity =
            data.result === 'sent'
              ? 'success'
              : data.result === 'failed'
                ? 'error'
                : data.result === 'disabled'
                  ? 'warning'
                  : 'info'
          panel.notify(severity, t(`check.${data.result}`, { count: data.dueCount }))
          await load()
        } catch (error) {
          panel.notify('error', String(error?.message || error))
        } finally {
          checking.value = false
        }
      }

      const openAddGame = () => {
        gameModal.value = { open: true, mode: 'add', uid: '', name: '' }
      }
      const openRenameGame = game => {
        gameModal.value = { open: true, mode: 'rename', uid: game.uid, name: game.name }
      }
      async function submitGame() {
        const modal = gameModal.value
        const name = modal.name.trim()
        if (!name) return
        const ok =
          modal.mode === 'add'
            ? await run('/game/add', { name }, 'saved')
            : await run('/game/rename', { uid: modal.uid, name }, 'saved')
        if (ok) gameModal.value.open = false
      }
      const removeGame = game => run('/game/remove', { uid: game.uid }, 'saved')

      const openAddEvent = (game, initialCycleType = 'monthly') => {
        eventModal.value = {
          open: true,
          mode: 'add',
          gameUid: game.uid,
          uid: '',
          name: '',
          cycleType: initialCycleType,
          refreshDay: 1,
          refreshDate: refreshDayToPickerDate(1),
          intervalDays: 7,
          startDate: todayIso(),
          remainingDays: DEFAULT_CARD_DAYS,
          expireDate: addDaysFromToday(DEFAULT_CARD_DAYS),
          remainingDaysChanged: true,
          remindEnabled: true,
          note: '',
        }
      }
      const openEditEvent = (game, item) => {
        const refreshDay = item.refreshDay ?? 1
        const isCard = item.cycleType === 'monthly_card'
        const expireDate = item.expireDate || addDaysFromToday(DEFAULT_CARD_DAYS)
        const remaining = isCard && typeof item.daysRemaining === 'number' ? item.daysRemaining : DEFAULT_CARD_DAYS
        eventModal.value = {
          open: true,
          mode: 'edit',
          gameUid: game.uid,
          uid: item.uid,
          name: item.name,
          cycleType: item.cycleType || 'monthly',
          refreshDay,
          refreshDate: refreshDayToPickerDate(refreshDay),
          intervalDays: item.intervalDays ?? 7,
          startDate: item.startDate || todayIso(),
          remainingDays: Math.max(0, remaining),
          expireDate,
          remainingDaysChanged: !isCard,
          remindEnabled: item.remindEnabled !== false,
          note: item.note,
        }
      }

      const cyclePreview = computed(() => previewCycle(eventModal.value))
      const eventFormInvalid = computed(() => {
        const modal = eventModal.value
        if (!modal.name.trim()) return true
        if (modal.cycleType === 'monthly_card') {
          return (
            modal.remainingDays == null ||
            !Number.isInteger(modal.remainingDays) ||
            modal.remainingDays < 0 ||
            modal.remainingDays > 3650 ||
            !parseYmdParts(modal.expireDate)
          )
        }
        if (modal.cycleType === 'interval') {
          return modal.intervalDays == null || !modal.startDate
        }
        return modal.refreshDay == null || !modal.refreshDate
      })

      async function submitEvent() {
        const modal = eventModal.value
        const name = modal.name.trim()
        if (eventFormInvalid.value) return
        const payload = {
          name,
          cycleType: modal.cycleType,
          refreshDay: modal.refreshDay ?? 1,
          intervalDays: modal.intervalDays ?? 7,
          startDate: modal.cycleType === 'interval' ? modal.startDate : undefined,
          expireDate:
            modal.cycleType === 'monthly_card' && !modal.remainingDaysChanged
              ? modal.expireDate
              : undefined,
          remainingDays:
            modal.cycleType === 'monthly_card' && modal.remainingDaysChanged
              ? modal.remainingDays
              : undefined,
          remindEnabled: modal.remindEnabled,
          note: modal.note,
        }
        const ok =
          modal.mode === 'add'
            ? await run('/event/add', { gameUid: modal.gameUid, ...payload }, 'saved')
            : await run('/event/update', { uid: modal.uid, ...payload }, 'saved')
        if (ok) eventModal.value.open = false
      }

      const setEventCompleted = (item, completed) =>
        run(
          '/event/complete',
          { uid: item.uid, completed },
          completed ? 'event.completedSuccess' : 'event.reopenedSuccess'
        )

      const renewMonthlyCard = item =>
        run('/event/renew', { uid: item.uid, days: DEFAULT_CARD_DAYS })

      const removeEvent = item => run('/event/remove', { uid: item.uid }, 'saved')

      function statusLabel(record) {
        if (record.cycleType === 'monthly_card') {
          if (record.status === 'expired') return t('status.expired')
          if (record.status === 'reminding') {
            return record.daysRemaining === 0 ? t('status.dueToday') : t('status.expiringSoon')
          }
          if (record.status === 'normal') return t('status.activeCard')
        }
        return t(`status.${record.status}`)
      }

      const columnsFor = game =>
        computed(() => [
          { title: t('event.name'), dataIndex: 'name', key: 'name', width: '18%', ellipsis: true },
          {
            title: t('event.refreshRule'),
            key: 'cycleRule',
            width: 120,
            customRender: ({ record }) =>
              record.cycleType === 'monthly_card'
                ? h(antd.Tag, { color: 'blue', class: 'per-card-tag' }, { default: () => t('event.cycleMonthlyCard') })
                : h(
                    'span',
                    { class: 'per-tabular' },
                    record.cycleType === 'interval'
                      ? t('event.intervalDaysValue', { days: record.intervalDays })
                      : t('event.refreshDayValue', { day: record.refreshDay })
                  ),
          },
          {
            title: t('event.nextRefresh'),
            dataIndex: 'nextRefreshDate',
            key: 'nextRefreshDate',
            width: 115,
            customRender: ({ record }) =>
              h('span', { class: 'per-tabular' }, record.nextRefreshDate),
          },
          {
            title: t('event.daysRemaining'),
            key: 'daysRemaining',
            width: 105,
            customRender: ({ record }) => {
              if (record.cycleType === 'monthly_card') {
                if (record.daysRemaining === 0) {
                  return h('span', { class: 'per-tabular per-due-today' }, t('card.dueToday'))
                }
                if (record.daysRemaining < 0) {
                  return h(
                    'span',
                    { class: 'per-tabular per-expired-text' },
                    t('card.expiredDaysValue', { days: Math.abs(record.daysRemaining) })
                  )
                }
              }
              return h(
                'span',
                { class: 'per-tabular' },
                t('event.daysRemainingValue', { days: record.daysRemaining })
              )
            },
          },
          {
            title: t('event.note'),
            dataIndex: 'note',
            key: 'note',
            ellipsis: true,
            customRender: ({ record }) =>
              h('span', { class: 'per-event-note' }, record.note || '—'),
          },
          {
            title: t('event.status'),
            key: 'status',
            width: 105,
            customRender: ({ record }) =>
              h(
                ui.StatusChip,
                { tone: STATUS_TONE[record.status] || 'neutral' },
                { default: () => statusLabel(record) }
              ),
          },
          {
            title: t('event.actions'),
            key: 'actions',
            width: 245,
            customRender: ({ record }) =>
              h(antd.Space, { size: 4 }, {
                default: () => [
                  record.cycleType === 'monthly_card'
                    ? h(
                        antd.Button,
                        {
                          class: 'per-complete-btn',
                          type: 'primary',
                          size: 'small',
                          icon: h(icons.ReloadOutlined),
                          disabled: busy.value,
                          'aria-label': t('card.renew30'),
                          onClick: () => void renewMonthlyCard(record),
                        },
                        { default: () => t('card.renew30') }
                      )
                    : record.completed
                      ? h(
                          antd.Button,
                          {
                            class: 'per-complete-btn',
                            type: 'default',
                            size: 'small',
                            icon: h(icons.CloseOutlined),
                            disabled: busy.value,
                            'aria-label': t('event.undoComplete'),
                            onClick: () => void setEventCompleted(record, false),
                          },
                          { default: () => t('event.undoComplete') }
                        )
                      : h(
                          antd.Button,
                          {
                            class: 'per-complete-btn',
                            type: 'primary',
                            size: 'small',
                            icon: h(icons.CheckOutlined),
                            disabled: busy.value,
                            'aria-label': t('event.confirmComplete'),
                            onClick: () => void setEventCompleted(record, true),
                          },
                          { default: () => t('event.confirmComplete') }
                        ),
                  h(
                    antd.Button,
                    {
                      type: 'link',
                      size: 'small',
                      disabled: busy.value,
                      'aria-label': t('common.edit'),
                      onClick: () => openEditEvent(game, record),
                    },
                    { default: () => t('common.edit') }
                  ),
                  h(
                    ui.ConfirmActionButton,
                    {
                      risk: 'low',
                      tone: 'danger',
                      title:
                        record.cycleType === 'monthly_card'
                          ? t('card.deleteConfirm', { name: record.name })
                          : t('event.deleteConfirm', { name: record.name }),
                      type: 'link',
                      size: 'small',
                      disabled: busy.value,
                      'aria-label': t('common.delete'),
                      confirm: () => removeEvent(record),
                    },
                    { default: () => t('common.delete') }
                  ),
                ],
              }),
          },
        ])

      const renderSettings = s =>
        h(
          ui.SectionCard,
          { variant: 'plain', title: t('settings.title') },
          {
            actions: () =>
              h(antd.Space, { wrap: true }, {
                default: () => [
                  h(
                    antd.Button,
                    {
                      loading: checking.value,
                      disabled: busy.value || testing.value,
                      onClick: () => void checkNow(),
                    },
                    () => t('settings.checkNow')
                  ),
                  h(
                    antd.Button,
                    {
                      loading: testing.value,
                      disabled: busy.value || checking.value,
                      onClick: () => void sendTestNotification(),
                    },
                    () => t('settings.sendTest')
                  ),
                ],
              }),
            default: () => [
              h(
                ui.SettingRow,
                { label: t('settings.enabled') },
                {
                  default: () =>
                    h(antd.Switch, {
                      checked: s.enabled,
                      disabled: busy.value,
                      onChange: toggleEnabled,
                    }),
                }
              ),
              h(
                ui.SettingRow,
                { label: t('settings.notifyTime'), hint: t('settings.notifyTimeHint') },
                {
                  default: () =>
                    h(antd.TimePicker, {
                      value: s.notifyTime,
                      valueFormat: 'HH:mm',
                      format: 'HH:mm',
                      allowClear: false,
                      disabled: busy.value,
                      style: { width: '120px' },
                      onChange: changeTime,
                    }),
                }
              ),
              h('p', { class: 'per-form-hint' }, t('settings.checkNowHint')),
            ],
          }
        )

      const renderGame = game =>
        h(
          ui.SectionCard,
          { key: game.uid, variant: 'sub', title: game.name },
          {
            actions: () =>
              h(antd.Space, { size: 4 }, {
                default: () => [
                  h(
                    antd.Button,
                    {
                      size: 'small',
                      disabled: busy.value,
                      onClick: () => openAddEvent(game, 'monthly'),
                    },
                    { default: () => t('event.add') }
                  ),
                  h(
                    antd.Button,
                    {
                      size: 'small',
                      disabled: busy.value,
                      onClick: () => openAddEvent(game, 'monthly_card'),
                    },
                    { default: () => t('card.add') }
                  ),
                  h(
                    antd.Button,
                    {
                      size: 'small',
                      type: 'text',
                      icon: h(icons.EditOutlined),
                      disabled: busy.value,
                      'aria-label': t('games.rename'),
                      onClick: () => openRenameGame(game),
                    }
                  ),
                  h(ui.ConfirmActionButton, {
                    risk: 'low',
                    tone: 'danger',
                    title: t('games.deleteConfirm', { name: game.name }),
                    type: 'text',
                    size: 'small',
                    danger: true,
                    disabled: busy.value,
                    icon: h(icons.DeleteOutlined),
                    'aria-label': t('games.delete'),
                    confirm: () => removeGame(game),
                  }),
                ],
              }),
            default: () =>
              h(antd.Table, {
                class: 'per-game-table',
                size: 'small',
                columns: columnsFor(game).value,
                dataSource: game.events,
                rowKey: 'uid',
                pagination: false,
                tableLayout: 'fixed',
                scroll: { x: 875 },
              }),
          }
        )

      const renderGames = s =>
        h(
          ui.SectionCard,
          { variant: 'plain', title: t('games.title') },
          {
            actions: () =>
              h(
                antd.Button,
                {
                  type: 'primary',
                  icon: h(icons.PlusOutlined),
                  disabled: busy.value,
                  onClick: openAddGame,
                },
                { default: () => t('games.add') }
              ),
            default: () =>
              s.games.length === 0
                ? h(ui.NoData, { description: t('games.empty') })
                : s.games.map(renderGame),
          }
        )

      const renderGameModal = () =>
        h(
          ui.AppModal,
          {
            open: gameModal.value.open,
            size: 'sm',
            footer: 'confirm',
            submitting: busy.value,
            okDisabled: !gameModal.value.name.trim(),
            title: gameModal.value.mode === 'add' ? t('games.add') : t('games.rename'),
            'onUpdate:open': value => {
              gameModal.value.open = value
            },
            onOk: () => void submitGame(),
          },
          {
            default: () =>
              h(antd.Form, { layout: 'vertical' }, {
                default: () =>
                  h(antd.FormItem, { label: t('game.name') }, {
                    default: () =>
                      h(antd.Input, {
                        value: gameModal.value.name,
                        maxlength: 50,
                        placeholder: t('game.name'),
                        'onUpdate:value': value => {
                          gameModal.value.name = value
                        },
                      }),
                  }),
              }),
          }
        )

      const renderDatePicker = (value, onSelect) =>
        h(antd.DatePicker, {
          value: value || undefined,
          valueFormat: 'YYYY-MM-DD',
          format: 'YYYY-MM-DD',
          allowClear: false,
          style: { width: '100%' },
          onChange: val => onSelect(extractIsoDate(val)),
        })

      const renderCardPreview = () => {
        const preview = cyclePreview.value
        if (!preview) return null
        if (preview.remaining < 0) {
          return h(
            'p',
            { class: 'per-cycle-preview per-expired-text' },
            t('card.previewExpired', preview)
          )
        }
        if (preview.remaining === 0) {
          return h(
            'p',
            { class: 'per-cycle-preview per-due-today' },
            t('card.previewToday', preview)
          )
        }
        return h('p', { class: 'per-cycle-preview' }, t('card.previewActive', preview))
      }

      const renderEventModal = () => {
        const isCard = eventModal.value.cycleType === 'monthly_card'
        const modalTitle =
          eventModal.value.mode === 'add'
            ? isCard
              ? t('card.add')
              : t('event.add')
            : isCard
              ? t('card.edit')
              : t('event.edit')

        return h(
          ui.AppModal,
          {
            open: eventModal.value.open,
            size: 'sm',
            footer: 'confirm',
            submitting: busy.value,
            okDisabled: eventFormInvalid.value,
            title: modalTitle,
            'onUpdate:open': value => {
              eventModal.value.open = value
            },
            onOk: () => void submitEvent(),
          },
          {
            default: () =>
              h(antd.Form, { layout: 'vertical' }, {
                default: () => [
                  h(antd.FormItem, { label: isCard ? t('card.name') : t('event.name') }, {
                    default: () =>
                      h(antd.Input, {
                        value: eventModal.value.name,
                        maxlength: 50,
                        placeholder: isCard ? t('card.namePlaceholder') : t('event.namePlaceholder'),
                        'onUpdate:value': value => {
                          eventModal.value.name = value
                        },
                      }),
                  }),
                  h(antd.FormItem, { label: t('event.cycleType') }, {
                    default: () =>
                      h(antd.RadioGroup, {
                        value: eventModal.value.cycleType,
                        optionType: 'button',
                        buttonStyle: 'solid',
                        options: [
                          { label: t('event.cycleMonthly'), value: 'monthly' },
                          { label: t('event.cycleInterval'), value: 'interval' },
                          { label: t('event.cycleMonthlyCard'), value: 'monthly_card' },
                        ],
                        'onUpdate:value': value => {
                          eventModal.value.cycleType = value
                          if (value === 'interval' && !eventModal.value.startDate) {
                            eventModal.value.startDate = todayIso()
                          } else if (value === 'monthly' && !eventModal.value.refreshDate) {
                            eventModal.value.refreshDate = refreshDayToPickerDate(eventModal.value.refreshDay)
                          } else if (value === 'monthly_card' && !eventModal.value.expireDate) {
                            eventModal.value.remainingDays = DEFAULT_CARD_DAYS
                            eventModal.value.expireDate = addDaysFromToday(DEFAULT_CARD_DAYS)
                            eventModal.value.remainingDaysChanged = true
                          }
                        },
                      }),
                  }),
                  ...(isCard
                    ? [
                        h(
                          antd.FormItem,
                          { label: t('card.remainingDays'), extra: t('card.remainingDaysHint') },
                          {
                            default: () => [
                              h(ui.NumberStepper, {
                                modelValue: eventModal.value.remainingDays,
                                min: 0,
                                max: 3650,
                                precision: 0,
                                ariaLabel: t('card.remainingDays'),
                                'onUpdate:modelValue': value => {
                                  eventModal.value.remainingDays = value
                                  eventModal.value.remainingDaysChanged = true
                                  if (typeof value === 'number' && Number.isInteger(value) && value >= 0) {
                                    eventModal.value.expireDate = addDaysFromToday(value)
                                  }
                                },
                              }),
                              renderCardPreview(),
                            ],
                          }
                        ),
                      ]
                    : eventModal.value.cycleType === 'interval'
                      ? [
                          h(
                            antd.FormItem,
                            { label: t('event.intervalDays'), extra: t('event.intervalDaysHint') },
                            {
                              default: () =>
                                h(ui.NumberStepper, {
                                  modelValue: eventModal.value.intervalDays,
                                  min: 1,
                                  max: 3650,
                                  precision: 0,
                                  ariaLabel: t('event.intervalDays'),
                                  'onUpdate:modelValue': value => {
                                    eventModal.value.intervalDays = value
                                  },
                                }),
                            }
                          ),
                          h(
                            antd.FormItem,
                            { label: t('event.startDate'), extra: t('event.startDateHint') },
                            {
                              default: () => [
                                renderDatePicker(eventModal.value.startDate, iso => {
                                  eventModal.value.startDate = iso
                                }),
                                cyclePreview.value
                                  ? h(
                                      'p',
                                      { class: 'per-cycle-preview' },
                                      t('event.cyclePreview', cyclePreview.value)
                                    )
                                  : null,
                              ],
                            }
                          ),
                        ]
                      : [
                          h(
                            antd.FormItem,
                            { label: t('event.refreshDay'), extra: t('event.refreshDayHint') },
                            {
                              default: () => [
                                renderDatePicker(eventModal.value.refreshDate, iso => {
                                  eventModal.value.refreshDate = iso
                                  const parts = parseYmdParts(iso)
                                  if (parts) {
                                    eventModal.value.refreshDay = parts.day
                                  }
                                }),
                                cyclePreview.value
                                  ? h(
                                      'p',
                                      { class: 'per-cycle-preview' },
                                      t('event.refreshDayPreview', {
                                        day: eventModal.value.refreshDay,
                                        ...cyclePreview.value,
                                      })
                                    )
                                  : null,
                              ],
                            }
                          ),
                        ]),
                  h(
                    antd.FormItem,
                    {
                      label: t('event.remindEnabled'),
                      extra: isCard ? t('card.remindEnabledHint') : t('event.remindEnabledHint'),
                    },
                    {
                      default: () =>
                        h(antd.Switch, {
                          checked: eventModal.value.remindEnabled,
                          onChange: value => {
                            eventModal.value.remindEnabled = value
                          },
                        }),
                    }
                  ),
                  h(antd.FormItem, { label: t('event.note') }, {
                    default: () =>
                      h(antd.Input, {
                        value: eventModal.value.note,
                        maxlength: 100,
                        placeholder: t('event.note'),
                        'onUpdate:value': value => {
                          eventModal.value.note = value
                        },
                      }),
                  }),
                ],
              }),
          }
        )
      }

      onMounted(() => void load())

      return () =>
        h('div', { class: 'per-page' }, [
          h(
            ui.StateView,
            { loading: loading.value, error: loadError.value || null, onRetry: () => void load() },
            { default: () => (state.value ? [renderSettings(state.value), renderGames(state.value)] : null) }
          ),
          renderGameModal(),
          renderEventModal(),
        ])
    },
  })
})()
