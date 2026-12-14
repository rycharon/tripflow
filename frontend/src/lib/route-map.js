/**
 * 地图渲染适配器（RouteMap）：
 * - 默认绘制离线经纬度网格 Canvas 点位图与有向路线箭头，支持缩放、拖拽与全览居中；
 * - 若后端配置了高德 JS Key（settings.key），则动态加载高德地图 SDK，并在加载失败时自动回退到离线点位图。
 */
const styles = {
  current: { color: "#16755f", width: 4, dashed: false },
  prior: { color: "#687972", width: 2.7, dashed: true },
  draft: { color: "#b35638", width: 4.2, dashed: false },
};

function project(points, width, height, zoom) {
  const longitudeScale = Math.cos((points[0]?.lat ?? 32) * Math.PI / 180);
  const xs = points.map((point) => point.lng * longitudeScale);
  const ys = points.map((point) => point.lat);
  const minX = Math.min(...xs);
  const maxX = Math.max(...xs);
  const minY = Math.min(...ys);
  const maxY = Math.max(...ys);
  const xPad = width < 480 ? 47 : 88;
  const yPad = height < 380 ? 55 : 70;
  const scale = Math.min(Math.max(width - xPad * 2, 1) / Math.max(maxX - minX, .018),
                         Math.max(height - yPad * 2, 1) / Math.max(maxY - minY, .018)) * zoom;
  const centerX = (minX + maxX) / 2;
  const centerY = (minY + maxY) / 2;
  return {
    point: ({ lng, lat }) => [width / 2 + (lng * longitudeScale - centerX) * scale,
                              height / 2 + (centerY - lat) * scale],
    minLng: (centerX - width / 2 / scale) / longitudeScale,
    maxLng: (centerX + width / 2 / scale) / longitudeScale,
    minLat: centerY - height / 2 / scale,
    maxLat: centerY + height / 2 / scale,
    metresPerPixel: 111200 / scale,
  };
}

function drawGrid(context, projection, width, height) {
  const wash = context.createLinearGradient(0, 0, width, height);
  wash.addColorStop(0, "#edf3e8");
  wash.addColorStop(1, "#e2eddf");
  context.fillStyle = wash;
  context.fillRect(0, 0, width, height);
  const drawLines = (increment, major) => {
    context.beginPath();
    context.strokeStyle = major ? "#c2d1c4" : "#d7e3d5";
    context.lineWidth = 1;
    context.font = "11px Consolas, monospace";
    context.fillStyle = "#61766c";
    for (let lng = Math.ceil(projection.minLng / increment) * increment;
         lng <= projection.maxLng; lng += increment) {
      const [x] = projection.point({ lng, lat: projection.minLat });
      const line = Math.round(x) + .5;
      context.moveTo(line, 0);
      context.lineTo(line, height);
      if (major && x > 50 && x < width - 72) context.fillText(lng.toFixed(2) + "°E", x + 4, 17);
    }
    for (let lat = Math.ceil(projection.minLat / increment) * increment;
         lat <= projection.maxLat; lat += increment) {
      const [, y] = projection.point({ lng: projection.minLng, lat });
      const line = Math.round(y) + .5;
      context.moveTo(0, line);
      context.lineTo(width, line);
      if (major && y > 52 && y < height - 41) context.fillText(lat.toFixed(2) + "°N", 8, y - 4);
    }
    context.stroke();
  };
  drawLines(.005, false);
  drawLines(.02, true);

  const metres = projection.metresPerPixel > 13 ? 1000 : 500;
  const bar = metres / projection.metresPerPixel;
  context.fillStyle = "#ffffffdf";
  context.fillRect(10, height - 32, Math.max(bar + 14, 77), 23);
  context.fillStyle = "#435d53";
  context.font = "11px Consolas, monospace";
  context.fillText(metres >= 1000 ? "1 km" : "500 m", 16, height - 19);
  context.fillRect(16, height - 15, bar, 2);
}

function drawLine(context, projection, points, style) {
  if (points.length < 2) return;
  context.save();
  context.beginPath();
  const pixels = points.map(projection.point);
  pixels.forEach(([x, y], index) => {
    if (index === 0) context.moveTo(x, y);
    else context.lineTo(x, y);
  });
  context.lineJoin = context.lineCap = "round";
  context.strokeStyle = "#fafdf8";
  context.lineWidth = style.width + 3;
  context.stroke();
  context.strokeStyle = style.color;
  context.lineWidth = style.width;
  if (style.dashed) context.setLineDash([7, 7]);
  context.stroke();
  if (!style.dashed) {
    for (let index = 1; index < pixels.length; index += 1) {
      const [x, y] = pixels[index - 1];
      const dx = pixels[index][0] - x;
      const dy = pixels[index][1] - y;
      if (Math.hypot(dx, dy) < 104) continue;
      context.save();
      context.translate(x + dx * .62, y + dy * .62);
      context.rotate(Math.atan2(dy, dx));
      context.beginPath();
      context.moveTo(5, 0);
      context.lineTo(-4, -4);
      context.lineTo(-4, 4);
      context.closePath();
      context.fillStyle = style.color;
      context.fill();
      context.restore();
    }
  }
  context.restore();
}

function pinButton(marker, selected, onSelect, inline = false) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "pin " + marker.kind + (inline ? " map-inline" : "");
  button.setAttribute("aria-label", marker.label);
  button.setAttribute("aria-pressed", String(marker.key === selected));
  button.dataset.stopKey = marker.key;
  button.append(document.createTextNode(marker.number ?? ""));
  const tip = document.createElement("span");
  tip.className = "pin-tip";
  tip.setAttribute("aria-hidden", "true");
  tip.textContent = marker.name;
  button.append(tip);
  button.addEventListener("click", () => onSelect(marker));
  return button;
}

function spreadPins(markers, projection, width, height) {
  const placed = [];
  const offsets = [[0, 0], [0, -34], [28, -20], [-28, -20], [33, 0], [-33, 0], [25, 24], [-25, 24], [0, 36]];
  for (const marker of markers) {
    const [originX, originY] = projection.point(marker);
    if (originX < 10 || originY < 10 || originX > width - 10 || originY > height - 10) continue;
    const radius = marker.kind === "point" ? 7 : 15;
    let position = [originX, originY];
    for (const [dx, dy] of offsets) {
      const x = originX + dx;
      const y = originY + dy;
      if (x < radius + 5 || y < radius + 5 || x > width - radius - 5 || y > height - radius - 5) continue;
      if (placed.every((other) => Math.hypot(other.x - x, other.y - y) >= other.radius + radius + 3)) {
        position = [x, y];
        break;
      }
    }
    placed.push({ marker, originX, originY, x: position[0], y: position[1], radius });
  }
  return placed;
}

export class RouteMap {
  constructor(elements, onSelect) {
    this.elements = elements;
    this.onSelect = onSelect;
    this.data = { reference: [], markers: [], lines: [], legend: [] };
    this.zoom = 1;
    this.overlays = [];
    this.observer = new ResizeObserver(() => this.draw());
    this.observer.observe(elements.stage);
  }

  destroy() {
    this.disposed = true;
    this.observer.disconnect();
    clearTimeout(this.deadline);
    this.onlineScript?.remove();
    this.online?.destroy();
  }

  setData(data) {
    this.data = data;
    this.elements.legend.replaceChildren(...data.legend.map(([kind, label]) => {
      const item = document.createElement("span");
      const icon = document.createElement("i");
      icon.className = "legend-mark " + kind;
      item.append(icon, document.createTextNode(label));
      return item;
    }));
    this.draw(true);
  }

  select(key) {
    this.data.selected = key;
    for (const pin of this.elements.stage.querySelectorAll("[data-stop-key]")) {
      pin.setAttribute("aria-pressed", String(pin.dataset.stopKey === key));
    }
  }

  adjust(amount) {
    if (this.onlineReady) {
      if (amount === 0) this.online.setFitView(this.overlays);
      else this.online.setZoom(this.online.getZoom() + amount);
    } else {
      this.zoom = amount === 0 ? 1 : Math.min(3, Math.max(.75, this.zoom * (amount > 0 ? 1.25 : .8)));
      this.draw();
    }
  }

  draw(reset = false) {
    if (this.disposed) return;
    if (this.onlineReady) {
      if (reset) this.drawOnline();
      return;
    }
    const { canvas, pins, stage } = this.elements;
    const width = stage.clientWidth;
    const height = stage.clientHeight;
    if (!width || !height) return;
    const ratio = window.devicePixelRatio || 1;
    canvas.width = Math.round(width * ratio);
    canvas.height = Math.round(height * ratio);
    const context = canvas.getContext("2d");
    context.scale(ratio, ratio);
    const { reference, markers, lines, selected } = this.data;
    const points = lines.length ? [...markers, ...lines.flatMap((route) => route.points)] : [...reference, ...markers];
    pins.replaceChildren();
    if (!points.length) {
      context.fillStyle = "#eaf1e7";
      context.fillRect(0, 0, width, height);
      return;
    }
    const projection = project(points, width, height, this.zoom);
    drawGrid(context, projection, width, height);

    const activeCoordinates = new Set(markers.map((marker) => marker.lng + "," + marker.lat));
    for (const point of reference) {
      if (activeCoordinates.has(point.lng + "," + point.lat)) continue;
      const [x, y] = projection.point(point);
      context.fillStyle = "#94aea0";
      context.beginPath();
      context.arc(x, y, 3.2, 0, Math.PI * 2);
      context.fill();
    }
    for (const line of lines) drawLine(context, projection, line.points, styles[line.kind]);
    for (const { marker, originX, originY, x, y } of spreadPins(markers, projection, width, height)) {
      if (originX !== x || originY !== y) {
        context.beginPath();
        context.moveTo(originX, originY);
        context.lineTo(x, y);
        context.strokeStyle = "#59736a";
        context.lineWidth = 1.3;
        context.stroke();
      }
      const pin = pinButton(marker, selected, this.onSelect);
      pin.style.left = x + "px";
      pin.style.top = y + "px";
      pins.append(pin);
      if (marker.kind === "point" && marker.atlasLabel) {
        const label = marker.atlasLabel;
        context.font = "600 13px Microsoft YaHei, sans-serif";
        const labelWidth = context.measureText(label).width;
        const labelX = Math.max(16, Math.min(width - labelWidth - 16, x + marker.labelOffset[0]));
        const labelY = y + marker.labelOffset[1];
        context.strokeStyle = "#eaf1e6";
        context.lineWidth = 5;
        context.strokeText(label, labelX, labelY);
        context.fillStyle = "#285244";
        context.fillText(label, labelX, labelY);
      }
    }
  }

  enableOnline(settings) {
    if (!settings) return;
    const { layer, map, schematic, north } = this.elements;
    const useSchematic = () => {
      if (this.disposed) return;
      this.onlineReady = false;
      if (this.online) this.online.destroy();
      this.online = null;
      map.hidden = true;
      schematic.hidden = false;
      north.hidden = false;
      layer.textContent = "底图未加载 · 点位示意";
      this.draw();
    };

    window._AMapSecurityConfig = { serviceHost: new URL(settings.service_host, location.origin).href };
    const script = document.createElement("script");
    this.onlineScript = script;
    const url = new URL("https://webapi.amap.com/maps");
    url.search = new URLSearchParams({ v: "2.0", key: settings.key }).toString();
    script.src = url.toString();
    script.async = true;
    let settled = false;
    const deadline = this.deadline = window.setTimeout(() => {
      settled = true;
      useSchematic();
    }, 7000);
    script.addEventListener("error", () => {
      if (settled || this.disposed) return;
      settled = true;
      clearTimeout(deadline);
      useSchematic();
    });
    script.addEventListener("load", () => {
      if (settled || this.disposed) return;
      if (!window.AMap?.Map) {
        settled = true;
        clearTimeout(deadline);
        useSchematic();
        return;
      }
      try {
        map.hidden = false;
        this.online = new window.AMap.Map(map.id, { center: [118.806, 32.041], zoom: 12, viewMode: "2D" });
        this.online.on("complete", () => {
          if (settled || this.disposed) return;
          settled = true;
          clearTimeout(deadline);
          try {
            this.drawOnline();
            this.onlineReady = true;
            schematic.hidden = true;
            north.hidden = true;
            layer.textContent = "高德底图";
          } catch {
            useSchematic();
          }
        });
      } catch {
        settled = true;
        clearTimeout(deadline);
        useSchematic();
      }
    });
    document.head.append(script);
  }

  drawOnline() {
    const { Marker, Polyline } = window.AMap;
    this.online.remove(this.overlays);
    const lines = this.data.lines.filter((route) => route.points.length > 1).map((route) => {
      const style = styles[route.kind];
      return new Polyline({ path: route.points.map(({ lng, lat }) => [lng, lat]), strokeColor: style.color,
        strokeWeight: style.width, strokeStyle: style.dashed ? "dashed" : "solid" });
    });
    const markers = this.data.markers.map((marker) => new Marker({
      position: [marker.lng, marker.lat],
      anchor: "center",
      content: pinButton(marker, this.data.selected, this.onSelect, true),
    }));
    this.overlays = [...lines, ...markers];
    if (this.overlays.length) {
      this.online.add(this.overlays);
      this.online.setFitView(this.overlays);
    }
  }
}
