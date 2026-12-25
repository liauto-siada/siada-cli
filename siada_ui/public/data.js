// Keep the original storage slot so existing demo sessions can migrate in place.
export const STORAGE_KEY = 'siada-proactive-demo:v1';
export const CATEGORIES = ['创作', '工作', '成长', '生活'];
export const KINDS = ['灵感', '随记', '决定', '进展'];
export const REVIEW_PERIODS = {
  daily: {
    label: '日报', eyebrow: 'A DAY TO REMEMBER', title: '今天，有几件事值得记住。',
    description: '回看重要的经历、决定和新认识，看看什么值得带到明天。',
    section: '今天，值得记住的事', subtitle: '一次尝试、一个念头，或还没想明白的问题。',
  },
  weekly: {
    label: '周报', eyebrow: 'A WEEK OF EXPERIENCE', title: '这一周，值得把这些经历放在一起看。',
    description: '把尝试和结果放在一起，看看哪些做法想继续，哪些需要调整。',
    section: '这一周，值得回看的事', subtitle: '进展、认识、生活里的时刻与仍在摸索的问题。',
  },
  monthly: {
    label: '月报', eyebrow: 'CONNECTING THE DOTS', title: '把这一段时间，连成自己的经历。',
    description: '回看能力、认识、关系和生活节奏，想想接下来把时间给什么。',
    section: '这个月，逐渐清楚的事', subtitle: '跨越不同日子的经历，看看什么正在形成，什么仍想保留。',
  },
};

export function localDate(value = new Date()) {
  if (value === null || value === '') return '';
  if (typeof value === 'string' && /^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  const date = new Date(value);
  return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, '0')}-${String(date.getDate()).padStart(2, '0')}`;
}

export function dayAt(offset = 0, hour = 12, minute = 0) {
  const date = new Date();
  date.setDate(date.getDate() + offset);
  date.setHours(hour, minute, 0, 0);
  return date.toISOString();
}

export function shiftDay(value, offset) {
  const date = new Date(`${localDate(value)}T12:00:00`);
  date.setDate(date.getDate() + offset);
  return localDate(date);
}

export function formatDate(value, options = {}) {
  if (!value) return '发生时间未知';
  return new Intl.DateTimeFormat('zh-CN', { month: 'long', day: 'numeric', ...options }).format(new Date(value));
}

export function formatTime(value) {
  if (!value) return '';
  return new Intl.DateTimeFormat('zh-CN', { hour: '2-digit', minute: '2-digit', hour12: false }).format(new Date(value));
}

export function dayLabel(value) {
  const day = localDate(value);
  if (day === localDate()) return '今天';
  if (day === shiftDay(new Date(), -1)) return '昨天';
  return formatDate(value, { weekday: 'short' });
}

// Dates are shifted only for fixtures; actual backend records keep their dates.
export function shiftWorkspaceDates(state, offset) {
  const dateFields = new Set(['occurredAt', 'recordedAt', 'createdAt', 'completedAt', 'scheduledAt']);
  const visit = (node) => {
    for (const [key, value] of Object.entries(node)) {
      if (dateFields.has(key) && typeof value === 'string' && /^\d{4}-\d{2}-\d{2}(T.*)?$/.test(value)) {
        if (value.length === 10) node[key] = shiftDay(value, offset);
        else {
          const date = new Date(value);
          date.setDate(date.getDate() + offset);
          node[key] = date.toISOString();
        }
      } else if (value && typeof value === 'object') visit(value);
    }
  };
  visit(state);
  return state;
}