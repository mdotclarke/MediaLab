/* QR codes for MediaLab pages: a small dependency-free generator. window.MediaLabQR.toSvg(text) */
(function () {
      const QRCodeGenerator = (() => {
        const EXP = new Uint8Array(512);
        const LOG = new Uint8Array(256);
        let x = 1;
        for (let i = 0; i < 255; i++) {
          EXP[i] = x;
          LOG[x] = i;
          x <<= 1;
          if (x & 0x100) x ^= 0x11d;
        }
        for (let i = 255; i < 512; i++) EXP[i] = EXP[i - 255];

        function gfMul(a, b) {
          return (a === 0 || b === 0) ? 0 : EXP[LOG[a] + LOG[b]];
        }

        function rsGenPoly(ecLen) {
          let poly = [1];
          for (let i = 0; i < ecLen; i++) {
            const next = new Array(poly.length + 1).fill(0);
            for (let j = 0; j < poly.length; j++) {
              next[j] ^= poly[j];
              next[j + 1] ^= gfMul(poly[j], EXP[i]);
            }
            poly = next;
          }
          return poly;
        }

        function rsEncode(data, ecLen) {
          const gen = rsGenPoly(ecLen);
          const msg = data.concat(new Array(ecLen).fill(0));
          for (let i = 0; i < data.length; i++) {
            const coef = msg[i];
            if (coef !== 0) {
              for (let j = 0; j < gen.length; j++) {
                msg[i + j] ^= gfMul(gen[j], coef);
              }
            }
          }
          return msg.slice(data.length);
        }

        // [version, totalDataBytes, ecBytesPerBlock, numBlocksGroup1, dataPerBlockG1, numBlocksG2, dataPerBlockG2, alignCoords]
        const SPECS = [
          [1, 19, 7, 1, 19, 0, 0, []],
          [2, 34, 10, 1, 34, 0, 0, [6, 18]],
          [3, 55, 15, 1, 55, 0, 0, [6, 22]],
          [4, 80, 20, 1, 80, 0, 0, [6, 26]],
          [5, 108, 26, 1, 108, 0, 0, [6, 30]],
          [6, 136, 18, 2, 68, 0, 0, [6, 34]],
          [7, 156, 20, 2, 78, 0, 0, [6, 22, 38]],
          [8, 194, 24, 2, 97, 0, 0, [6, 24, 42]],
          [9, 232, 30, 2, 116, 0, 0, [6, 26, 46]],
          [10, 274, 18, 2, 68, 2, 69, [6, 28, 50]],
          [12, 370, 24, 2, 92, 2, 93, [6, 32, 58]],
          [15, 523, 22, 5, 87, 1, 88, [6, 26, 46, 66]],
          [18, 721, 30, 5, 120, 1, 121, [6, 30, 54, 78]],
          [22, 1006, 28, 2, 111, 7, 112, [6, 26, 50, 74, 98]],
          [26, 1370, 28, 10, 114, 2, 115, [6, 30, 58, 86, 114]],
          [30, 1735, 30, 11, 115, 4, 116, [6, 26, 52, 78, 104, 130]]
        ];

        function toSvg(text) {
          const bytes = new TextEncoder().encode(text);
          let spec = null;
          for (const s of SPECS) {
            const headerBytes = s[0] < 10 ? 2 : 3;
            if (bytes.length + headerBytes <= s[1]) { spec = s; break; }
          }
          if (!spec) {
            return '<div style="padding:14px;font-size:12px;color:#6c6258;">Pairing payload too large for QR; use Copy Text below.</div>';
          }

          const [ver, totalData, ecPerBlock, b1, d1, b2, d2, align] = spec;
          const size = ver * 4 + 17;

          // Bit buffer
          const bits = [];
          const pushBits = (val, len) => {
            for (let i = len - 1; i >= 0; i--) bits.push((val >> i) & 1);
          };
          pushBits(0b0100, 4); // Byte mode
          pushBits(bytes.length, ver < 10 ? 8 : 16);
          for (const b of bytes) pushBits(b, 8);
          const capBits = totalData * 8;
          for (let i = 0; i < 4 && bits.length < capBits; i++) bits.push(0);
          while (bits.length % 8 !== 0) bits.push(0);
          const pads = [0xec, 0x11];
          let pIdx = 0;
          while (bits.length < capBits) {
            pushBits(pads[pIdx % 2], 8);
            pIdx++;
          }

          const dataBytes = [];
          for (let i = 0; i < bits.length; i += 8) {
            let v = 0;
            for (let j = 0; j < 8; j++) v = (v << 1) | bits[i + j];
            dataBytes.push(v);
          }

          // Split into blocks & compute RS
          const dataBlocks = [];
          const ecBlocks = [];
          let offset = 0;
          for (let i = 0; i < b1; i++) {
            const blk = dataBytes.slice(offset, offset + d1);
            dataBlocks.push(blk);
            ecBlocks.push(rsEncode(blk, ecPerBlock));
            offset += d1;
          }
          for (let i = 0; i < b2; i++) {
            const blk = dataBytes.slice(offset, offset + d2);
            dataBlocks.push(blk);
            ecBlocks.push(rsEncode(blk, ecPerBlock));
            offset += d2;
          }

          const finalBytes = [];
          const maxD = Math.max(d1, d2);
          for (let i = 0; i < maxD; i++) {
            for (const blk of dataBlocks) if (i < blk.length) finalBytes.push(blk[i]);
          }
          for (let i = 0; i < ecPerBlock; i++) {
            for (const blk of ecBlocks) if (i < blk.length) finalBytes.push(blk[i]);
          }

          // Matrix setup
          const mat = Array.from({ length: size }, () => new Int8Array(size).fill(-1));
          const reserved = Array.from({ length: size }, () => new Uint8Array(size));

          const setMod = (r, c, val, isRes) => {
            if (r < 0 || r >= size || c < 0 || c >= size) return;
            mat[r][c] = val;
            if (isRes) reserved[r][c] = 1;
          };

          const drawFinder = (r0, c0) => {
            for (let r = -1; r <= 7; r++) {
              for (let c = -1; c <= 7; c++) {
                const rr = r0 + r, cc = c0 + c;
                if (rr < 0 || rr >= size || cc < 0 || cc >= size) continue;
                const on = (r >= 0 && r <= 6 && c >= 0 && c <= 6) &&
                  (r === 0 || r === 6 || c === 0 || c === 6 || (r >= 2 && r <= 4 && c >= 2 && c <= 4));
                setMod(rr, cc, on ? 1 : 0, true);
              }
            }
          };

          drawFinder(0, 0);
          drawFinder(0, size - 7);
          drawFinder(size - 7, 0);

          // Alignment patterns
          for (const ar of align) {
            for (const ac of align) {
              if (reserved[ar][ac]) continue;
              for (let r = -2; r <= 2; r++) {
                for (let c = -2; c <= 2; c++) {
                  const on = Math.abs(r) === 2 || Math.abs(c) === 2 || (r === 0 && c === 0);
                  setMod(ar + r, ac + c, on ? 1 : 0, true);
                }
              }
            }
          }

          // Timing patterns
          for (let i = 8; i < size - 8; i++) {
            if (!reserved[6][i]) setMod(6, i, i % 2 === 0 ? 1 : 0, true);
            if (!reserved[i][6]) setMod(i, 6, i % 2 === 0 ? 1 : 0, true);
          }

          // Dark module & reserve format/version areas
          setMod(size - 8, 8, 1, true);
          for (let i = 0; i < 9; i++) {
            if (i !== 6) {
              reserved[8][i] = 1;
              reserved[i][8] = 1;
            }
          }
          for (let i = 0; i < 8; i++) {
            reserved[8][size - 1 - i] = 1;
            reserved[size - 1 - i][8] = 1;
          }
          if (ver >= 7) {
            for (let r = 0; r < 6; r++) {
              for (let c = size - 11; c < size - 8; c++) {
                reserved[r][c] = 1;
                reserved[c][r] = 1;
              }
            }
          }

          // Place data bits (mask 0: (r + c) % 2 === 0)
          const bitStream = [];
          for (const b of finalBytes) {
            for (let i = 7; i >= 0; i--) bitStream.push((b >> i) & 1);
          }

          let bitIdx = 0;
          let dir = -1;
          for (let col = size - 1; col > 0; col -= 2) {
            if (col === 6) col--;
            for (let step = 0; step < size; step++) {
              const r = dir === -1 ? size - 1 - step : step;
              for (let dx = 0; dx < 2; dx++) {
                const c = col - dx;
                if (!reserved[r][c]) {
                  const bit = bitIdx < bitStream.length ? bitStream[bitIdx++] : 0;
                  const masked = ((r + c) % 2 === 0) ? (bit ^ 1) : bit;
                  mat[r][c] = masked;
                }
              }
            }
            dir = -dir;
          }

          // Format info for EC-L (01) + Mask 0 (000) -> 0b01000 -> BCH = 111011111000100
          const fmtBits = [1, 1, 1, 0, 1, 1, 1, 1, 1, 0, 0, 0, 1, 0, 0];
          const fmtCoords1 = [[8, 0], [8, 1], [8, 2], [8, 3], [8, 4], [8, 5], [8, 7], [8, 8], [7, 8], [5, 8], [4, 8], [3, 8], [2, 8], [1, 8], [0, 8]];
          const fmtCoords2 = [[size - 1, 8], [size - 2, 8], [size - 3, 8], [size - 4, 8], [size - 5, 8], [size - 6, 8], [size - 7, 8], [8, size - 8], [8, size - 7], [8, size - 6], [8, size - 5], [8, size - 4], [8, size - 3], [8, size - 2], [8, size - 1]];
          for (let i = 0; i < 15; i++) {
            mat[fmtCoords1[i][0]][fmtCoords1[i][1]] = fmtBits[i];
            mat[fmtCoords2[i][0]][fmtCoords2[i][1]] = fmtBits[i];
          }

          // Version info for ver >= 7
          if (ver >= 7) {
            let vBits = ver << 12;
            let rem = vBits;
            for (let i = 17; i >= 12; i--) {
              if ((rem >> i) & 1) rem ^= (0x1f25 << (i - 12));
            }
            const vCode = vBits | rem;
            for (let i = 0; i < 18; i++) {
              const b = (vCode >> i) & 1;
              const r = Math.floor(i / 3);
              const c = size - 11 + (i % 3);
              mat[r][c] = b;
              mat[c][r] = b;
            }
          }

          let paths = '';
          for (let r = 0; r < size; r++) {
            for (let c = 0; c < size; c++) {
              if (mat[r][c] === 1) {
                paths += `M${c + 2} ${r + 2}h1v1h-1z`;
              }
            }
          }
          const vb = size + 4;
          return `<svg viewBox="0 0 ${vb} ${vb}" shape-rendering="crispEdges"><rect width="${vb}" height="${vb}" fill="#ffffff"/><path d="${paths}" fill="#1f1b18"/></svg>`;
        }

        return { toSvg };
      })();
  window.MediaLabQR = QRCodeGenerator;
})();
