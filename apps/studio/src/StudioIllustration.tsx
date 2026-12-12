import { FileText, PanelsTopLeft, Workflow } from "lucide-react";

export function Illustration() {
  const plate =
    "M-128 -5 Q-139 1 -128 7 L-10 67 Q0 72 10 67 L128 7 Q139 1 128 -5 L10 -65 Q0 -70 -10 -65Z";
  return (
    <svg className="art" viewBox="0 0 540 220" fill="none" aria-hidden="true">
      <defs>
        <linearGradient id="glass" x1="0" x2="1" y1="0" y2="1">
          <stop stopColor="#f9faff" />
          <stop offset=".47" stopColor="#dfe4fe" />
          <stop offset="1" stopColor="#8794df" />
        </linearGradient>
        <linearGradient id="jade">
          <stop stopColor="#1634de" />
          <stop offset=".48" stopColor="#97a4ea" />
          <stop offset=".53" stopColor="#2742d8" />
          <stop offset="1" stopColor="#0733c4" />
        </linearGradient>
        <linearGradient id="foam" x1="0" y1="0" x2="1" y2="1">
          <stop stopColor="#fff" />
          <stop offset="1" stopColor="#dde1fb" />
        </linearGradient>
        <pattern id="mesh" width="48" height="24" patternUnits="userSpaceOnUse">
          <path
            d="M0 12 24 0 48 12 24 24Z"
            stroke="#8394ed"
            strokeOpacity=".17"
            strokeWidth=".8"
          />
        </pattern>
        <filter id="shadow" x="-.6" y="-.6" width="2.3" height="2.5">
          <feDropShadow
            dx="0"
            dy="9"
            stdDeviation="9"
            floodColor="#0734c7"
            floodOpacity=".24"
          />
        </filter>
      </defs>
      <path d="M0 0h540v220H0z" fill="url(#mesh)" />
      <g stroke="#737fc6" strokeWidth="1.1">
        <path
          d="M14 127 68 100 213 173M436 111 510 74M289 89 164 26 99 59M353 174 392 194 512 134"
          strokeDasharray="4 4"
        />
        <path d="M15 195 116 144 146 159 281 91 385 39 421 57 503 16M364 129 442 168 534 122M126 77 148 88 187 68" />
      </g>
      {[
        [68, 100],
        [116, 144],
        [385, 39],
        [442, 168],
        [164, 26],
        [510, 74],
        [392, 194],
        [126, 77],
      ].map(([x, y], i) => (
        <circle
          cx={x}
          cy={y}
          r={i % 2 ? 3 : 4}
          fill="#344cd6"
          stroke="white"
          strokeWidth="1.6"
          key={x}
        />
      ))}
      <g transform="translate(283 80) scale(.98)" filter="url(#shadow)">
        {[58, 29, 0].map((v, i) => (
          <g key={v} transform={"translate(0 " + v + ")"}>
            <path d={plate} fill="url(#jade)" transform="translate(0 9)" />
            <path d="M-133 1v9L0 76l133-66V1L0 62z" fill="url(#jade)" />
            <path
              d={plate}
              fill={i === 2 ? "url(#glass)" : i === 1 ? "#93a4fa" : "#5368e5"}
              stroke="#f0f2fe"
              strokeWidth="1.8"
            />
            <path
              d={plate}
              transform="scale(.90)"
              stroke="#fff"
              opacity=".76"
            />
          </g>
        ))}
        <g
          transform="matrix(.82 .419 -.82 .419 0 1)"
          stroke="#4059dd"
          strokeWidth="3"
        >
          <path d="M-27-38H0V38H28M-34 21H0M32-13H0" />
          {[
            [-36, -38],
            [40, 38],
            [-42, 21],
            [42, -13],
            [0, 0],
          ].map(([x, y], i) => (
            <rect
              key={i}
              x={x - 11}
              y={y - 11}
              width="22"
              height="22"
              rx="5"
              fill={i === 4 ? "#415bde" : "#fff"}
            />
          ))}
        </g>
      </g>
      {([
        [118, 57, FileText, -10],
        [441, 58, PanelsTopLeft, 10],
        [405, 150, Workflow, 8],
      ] as const).map(([x, y, I, a]) => (
        <g
          key={x}
          transform={"translate(" + x + " " + y + ") rotate(" + a + ")"}
          filter="url(#shadow)"
        >
          <rect x="-23" y="-21" width="46" height="46" rx="12" fill="#9aa4dc" />
          <rect
            x="-23"
            y="-23"
            width="46"
            height="46"
            rx="12"
            stroke="white"
            strokeWidth="2"
            fill="url(#foam)"
          />
          <I
            x="-12"
            y="-12"
            width="24"
            height="24"
            color="#0f2bcd"
            strokeWidth="1.8"
          />
        </g>
      ))}
      {[
        [169, 132],
        [340, 26],
        [487, 111],
        [92, 180],
      ].map(([x, y]) => (
        <path
          key={x}
          transform={"translate(" + x + " " + y + ")"}
          d="M0-8Q1-1 7 0Q1 1 0 8Q-1 1-7 0Q-1-1 0-8Z"
          fill="#2340df"
        />
      ))}
    </svg>
  );
}
