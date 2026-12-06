
import 'dotenv/config';

import express from 'express';
import cors from 'cors';
import mqtt from 'mqtt';
import parquet from 'parquetjs-lite';

import fs from 'node:fs/promises';
import path from 'node:path';
import os from 'node:os';
import crypto from 'node:crypto';

import {
  S3Client,
  HeadBucketCommand,
  CreateBucketCommand,
  PutObjectCommand,
  PutBucketVersioningCommand,
  PutPublicAccessBlockCommand,
  GetBucketLifecycleConfigurationCommand,
  PutBucketLifecycleConfigurationCommand,
  ListObjectsV2Command,
  GetObjectCommand
} from '@aws-sdk/client-s3';

import {
  GlueClient,
  GetDatabaseCommand,
  CreateDatabaseCommand
} from '@aws-sdk/client-glue';

// =====================================================
// CONFIGURAÇÕES
// =====================================================

const REGION = process.env.AWS_REGION || 'us-east-1';
const API_ONLY = process.env.API_ONLY === 'true';
const PREFIX = process.env.BUCKET_PREFIX || (API_ONLY ? 'api-only' : undefined);
const PORT = Number(process.env.PORT || 3000);

if (!PREFIX || !/^[a-z0-9][a-z0-9-]{1,50}[a-z0-9]$/.test(PREFIX)) {
  throw new Error('BUCKET_PREFIX inválido. Use letras minúsculas, números e hífens.');
}

const BUCKETS = {
  bronze: `${PREFIX}-bronze`,
  silver: `${PREFIX}-silver`,
  gold: `${PREFIX}-gold`
};

const BRONZE_TO_SILVER_MANIFEST = 'control/bronze-to-silver/processed.json';

const SILVER_TO_GOLD_MANIFEST = 'control/silver-to-gold/processed.json';

const s3 = new S3Client({ region: REGION });
const glue = new GlueClient({ region: REGION });

const app = express();

app.use(cors());
app.use(express.json({ limit: '2mb' }));

// =====================================================
// ESTADO DA APLICAÇÃO
// =====================================================

let mqttClient;
let processing = false;

const sensorBuffer = [];

const machineMetrics = new Map();

const machineSequences = new Map();

const counters = {
  received: 0,
  processed: 0,
  incidents: 0,
  errors: 0
};

// =====================================================
// FUNÇÕES AUXILIARES
// =====================================================

function safeName(value) {
  return String(value || 'maquina-desconhecida')
    .toLowerCase()
    .replace(/[^a-z0-9_-]/g, '-')
    .slice(0, 80);
}

function dateParts(date) {
  return {
    year: date.getUTCFullYear(),
    month: String(date.getUTCMonth() + 1).padStart(2, '0'),
    day: String(date.getUTCDate()).padStart(2, '0')
  };
}

function s3DatePath(date) {
  const p = dateParts(date);
  return `year=${p.year}/month=${p.month}/day=${p.day}`;
}

function validateReading(data) {
  const machine = String(data.machine_id || data.estacao || '').trim();

  const vibration = Number(
    data.vibration ?? data.vibracao ?? data.medida_sensor
  );

  const temperature = Number(
    data.temperature ?? data.temperatura_motor
  );

  const timestamp = new Date(data.timestamp || Date.now());

  if (!machine) throw new Error('machine_id n?o informado');

  if (!Number.isFinite(vibration) || vibration < 0) {
    throw new Error('Vibra??o inv?lida');
  }

  if (!Number.isFinite(temperature) || temperature < -50 || temperature > 200) {
    throw new Error('Temperatura inv?lida');
  }

  if (Number.isNaN(timestamp.getTime())) {
    throw new Error('Timestamp inv?lido');
  }

  const vibrationThreshold = Number(data.vibration_threshold ?? 1.2);
  const temperatureThreshold = Number(data.temperature_threshold ?? 38);

  if (!Number.isFinite(vibrationThreshold) || vibrationThreshold < 0) {
    throw new Error('Limite de vibra??o inv?lido');
  }

  if (!Number.isFinite(temperatureThreshold) || temperatureThreshold < -50) {
    throw new Error('Limite de temperatura inv?lido');
  }

  const incomingStatus = String(
    data.status ?? data.status_maquina ?? ''
  ).trim().toLowerCase();

  const statusMap = {
    normal: 'Normal',
    alert: 'Alerta',
    alerta: 'Alerta',
    critical: 'Cr?tico',
    critico: 'Cr?tico',
    'cr?tico': 'Cr?tico'
  };

  let status = statusMap[incomingStatus];

  if (!status) {
    status = (
      vibration >= vibrationThreshold ||
      temperature >= temperatureThreshold
    ) ? 'Alerta' : 'Normal';
  }

  const previousSequence = machineSequences.get(machine) || 0;
  const incomingSequence = Number(data.sequence ?? data.sequencia);

  const sequence = (
    Number.isSafeInteger(incomingSequence) && incomingSequence > 0
  ) ? incomingSequence : previousSequence + 1;

  machineSequences.set(machine, Math.max(previousSequence, sequence));

  return {
    id: crypto.randomUUID(),
    machine_id: machine,
    timestamp: timestamp.toISOString(),
    sequence,
    vibration,
    temperature,
    vibration_threshold: vibrationThreshold,
    temperature_threshold: temperatureThreshold,
    status
  };
}

// =====================================================
// CRIAÇÃO AUTOMÁTICA DOS BUCKETS
// =====================================================

async function ensureBucket(name, layer) {
  try {
    await s3.send(new HeadBucketCommand({ Bucket: name }));

    console.log(`Bucket existente: ${name}`);

  } catch (error) {

    const missing = [
      'NotFound',
      'NoSuchBucket',
      'NoSuchBucketException'
    ].includes(error.name) || error.$metadata?.httpStatusCode === 404;

    if (!missing) {
      throw new Error(
        `Não foi possível verificar o bucket ${name}: ${error.message}`
      );
    }

    await s3.send(
      new CreateBucketCommand({
        Bucket: name
      })
    );

    console.log(`Bucket criado: ${name}`);
  }

  // Bloqueia acesso público
  await s3.send(
    new PutPublicAccessBlockCommand({
      Bucket: name,
      PublicAccessBlockConfiguration: {
        BlockPublicAcls: true,
        IgnorePublicAcls: true,
        BlockPublicPolicy: true,
        RestrictPublicBuckets: true
      }
    })
  );

  // Versionamento
  await s3.send(
    new PutBucketVersioningCommand({
      Bucket: name,
      VersioningConfiguration: {
        Status: 'Enabled'
      }
    })
  );

  // Cria prefixos lógicos
  const folders = [
    'readings/',
    'incidents/',
    'configurations/'
  ];

  for (const folder of folders) {
    await s3.send(
      new PutObjectCommand({
        Bucket: name,
        Key: `${folder}.keep`,
        Body: ''
      })
    );
  }

  // Retenção de 240 dias somente no Bronze
  if (layer === 'bronze') {
    const managedRuleIds = new Set([
      'bronze-retention-240-days',
      'bronze-incidents-retention-240-days'
    ]);

    let existingRules = [];

    try {
      const lifecycle = await s3.send(
        new GetBucketLifecycleConfigurationCommand({
          Bucket: name
        })
      );

      existingRules = lifecycle.Rules || [];
    } catch (error) {
      const noConfiguration =
        error.name === 'NoSuchLifecycleConfiguration' ||
        error.$metadata?.httpStatusCode === 404;

      if (!noConfiguration) {
        throw error;
      }
    }

    const preservedRules = existingRules.filter(
      rule => !managedRuleIds.has(rule.ID)
    );

    await s3.send(
      new PutBucketLifecycleConfigurationCommand({
        Bucket: name,
        LifecycleConfiguration: {
          Rules: [
            ...preservedRules,
            {
              ID: 'bronze-retention-240-days',
              Status: 'Enabled',
              Filter: { Prefix: 'readings/' },
              Expiration: { Days: 240 }
            },
            {
              ID: 'bronze-incidents-retention-240-days',
              Status: 'Enabled',
              Filter: { Prefix: 'incidents/' },
              Expiration: { Days: 240 }
            }
          ]
        }
      })
    );
  }

  console.log(`Configuração concluída: ${name}`);
}

// =====================================================
// AWS GLUE DATA CATALOG
// =====================================================

async function ensureGlueDatabase() {
  const database = process.env.GLUE_DATABASE || 'iot_lakehouse';

  try {
    await glue.send(
      new GetDatabaseCommand({
        Name: database
      })
    );

    console.log(`Glue Database existente: ${database}`);

  } catch (error) {
    if (error.name !== 'EntityNotFoundException') {
      throw error;
    }

    await glue.send(
      new CreateDatabaseCommand({
        DatabaseInput: {
          Name: database,
          Description: 'Catalogo do IoT Lakehouse Pick and Place'
        }
      })
    );

    console.log(`Glue Database criado: ${database}`);
  }
}

// =====================================================
// INICIALIZAÇÃO DA INFRAESTRUTURA
// =====================================================

async function initializeInfrastructure() {
  console.log('\nInicializando AWS Lakehouse...\n');

  await ensureBucket(BUCKETS.bronze, 'bronze');
  await ensureBucket(BUCKETS.silver, 'silver');
  await ensureBucket(BUCKETS.gold, 'gold');

  await ensureGlueDatabase();

  console.log('\nInfraestrutura AWS pronta!\n');
}

// =====================================================
// BRONZE - DADOS ORIGINAIS
// =====================================================

async function getS3Json(bucket, key) {
  const response = await s3.send(
    new GetObjectCommand({
      Bucket: bucket,
      Key: key
    })
  );

  const body = await response.Body.transformToString('utf-8');
  return JSON.parse(body);
}

async function listS3Objects(bucket, prefix) {
  const objects = [];
  let continuationToken;

  do {
    const response = await s3.send(
      new ListObjectsV2Command({
        Bucket: bucket,
        Prefix: prefix,
        ContinuationToken: continuationToken
      })
    );

    objects.push(...(response.Contents || []));
    continuationToken = response.IsTruncated
      ? response.NextContinuationToken
      : undefined;
  } while (continuationToken);

  return objects;
}

function classifyIncident(payload) {
  const temperatureMax = Number(payload.temp_max);
  const temperatureThreshold = Number(payload.temperature_threshold);
  const vibrationPeak = Number(payload.vib_peak);
  const vibrationThreshold = Number(payload.vibration_threshold);

  const temperatureExceeded =
    Number.isFinite(temperatureMax) &&
    Number.isFinite(temperatureThreshold) &&
    temperatureMax > temperatureThreshold;

  const vibrationExceeded =
    Number.isFinite(vibrationPeak) &&
    Number.isFinite(vibrationThreshold) &&
    vibrationPeak > vibrationThreshold;

  if (temperatureExceeded && vibrationExceeded) {
    return 'temperatura_e_vibracao';
  }

  if (temperatureExceeded) {
    return 'temperatura';
  }

  if (vibrationExceeded) {
    return 'vibracao';
  }

  return 'nao_identificado';
}

function getSaoPauloDate(date = new Date()) {
  const parts = new Intl.DateTimeFormat('en-CA', {
    timeZone: 'America/Sao_Paulo',
    year: 'numeric',
    month: '2-digit',
    day: '2-digit'
  }).formatToParts(date);

  const values = Object.fromEntries(
    parts.map(part => [part.type, part.value])
  );

  return `${values.year}-${values.month}-${values.day}`;
}

async function getIncidentsForDate(date) {
  const [year, month, day] = date.split('-').map(Number);

  // O dia em São Paulo começa às 03:00 UTC.
  // Portanto, precisamos consultar as partições UTC do dia
  // informado e do dia seguinte.
  const start = new Date(Date.UTC(year, month - 1, day));
  const next = new Date(start);
  next.setUTCDate(next.getUTCDate() + 1);

  const utcDates = [
    start.toISOString().slice(0, 10),
    next.toISOString().slice(0, 10)
  ];

  const incidentObjects = [];

  for (const utcDate of utcDates) {
    const [y, m, d] = utcDate.split('-');

    const prefix = `incidents/year=${y}/month=${m}/day=${d}/`;

    const objects = await listS3Objects(BUCKETS.bronze, prefix);
    incidentObjects.push(...objects);
  }

  const incidents = [];

  for (const object of incidentObjects) {
    try {
      const incident = await getS3Json(
        BUCKETS.bronze,
        object.Key
      );

      if (!incident.id || !incident.machine_id || !incident.timestamp) {
        continue;
      }

      const timestamp = new Date(incident.timestamp);

      if (
        !Number.isFinite(timestamp.getTime()) ||
        getSaoPauloDate(timestamp) !== date
      ) {
        continue;
      }

      const [y, m, d] = timestamp.toISOString().slice(0, 10).split('-');

      const readingKey =
        `readings/year=${y}/month=${m}/day=${d}/` +
        `machine=${safeName(incident.machine_id)}/${incident.id}.json`;

      let originalPayload = {};

      try {
        const reading = await getS3Json(BUCKETS.bronze, readingKey);
        originalPayload = reading.original_payload || {};
      } catch (error) {
        console.warn(
          `[INCIDENTES] Leitura original não encontrada: ${incident.id}`
        );
      }

      const reason = classifyIncident(originalPayload);

      incidents.push({
        machine: incident.machine_id,
        machine_name: `Pick-and-Place ${incident.machine_id.slice(-2)}`,
        timestamp: incident.timestamp,
        temperature: incident.temperature,
        vibration: incident.vibration,
        reason
      });
    } catch (error) {
      console.error(
        `[INCIDENTES] Erro ao processar ${object.Key}:`,
        error.message
      );
    }
  }

  return incidents.sort(
    (a, b) => new Date(b.timestamp) - new Date(a.timestamp)
  );
}

async function getIncidentsBetween(startTime, endTime) {
  const startDate = getSaoPauloDate(startTime);
  const endDate = getSaoPauloDate(endTime);

  const incidents = [];
  const currentDate = new Date(`${startDate}T00:00:00Z`);
  const lastDate = new Date(`${endDate}T00:00:00Z`);

  while (currentDate <= lastDate) {
    const date = currentDate.toISOString().slice(0, 10);

    const dailyIncidents = await getIncidentsForDate(date);

    incidents.push(
      ...dailyIncidents.filter((incident) => {
        const timestamp = new Date(incident.timestamp);
        return timestamp >= startTime && timestamp <= endTime;
      })
    );

    currentDate.setUTCDate(currentDate.getUTCDate() + 1);
  }

  return incidents.sort(
    (a, b) => new Date(a.timestamp) - new Date(b.timestamp)
  );
}

function buildManagementReport(incidents, startTime, endTime) {
  const periodDays = ['24h', '7d', '30d', '90d'];
  const daily = {};
  const combinedDaily = {};
  const plannedHoursDaily = {};
  const reasons = {};

  const firstDay = getSaoPauloDate(startTime);
  const lastDay = getSaoPauloDate(endTime);

  const current = new Date(`${firstDay}T00:00:00Z`);
  const last = new Date(`${lastDay}T00:00:00Z`);

  while (current <= last) {
    const date = current.toISOString().slice(0, 10);

    daily[date] = 0;
    combinedDaily[date] = 0;

    const dayStart = new Date(`${date}T00:00:00-03:00`);
    const dayEnd = new Date(dayStart.getTime() + 24 * 60 * 60 * 1000);

    const overlapStart = Math.max(startTime.getTime(), dayStart.getTime());
    const overlapEnd = Math.min(endTime.getTime(), dayEnd.getTime());

    const overlapHours = Math.max(0, overlapEnd - overlapStart) / 3600000;

    plannedHoursDaily[date] = Number((overlapHours * (20 / 24)).toFixed(2));

    current.setUTCDate(current.getUTCDate() + 1);
  }

  for (const incident of incidents) {
    const date = getSaoPauloDate(new Date(incident.timestamp));
    const reason = incident.reason || 'nao_identificado';

    daily[date] = (daily[date] || 0) + 1;
    reasons[reason] = (reasons[reason] || 0) + 1;

    if (reason === 'temperatura_e_vibracao') {
      combinedDaily[date] = (combinedDaily[date] || 0) + 1;
    }
  }

  const combinedTotal = Object.values(combinedDaily)
    .reduce((total, count) => total + count, 0);

  const mostIncidentEntry = Object.entries(daily)
    .sort((a, b) => b[1] - a[1])[0];

  const mostExpensiveEntry = Object.entries(combinedDaily)
    .filter(([, count]) => count > 0)
    .sort((a, b) => b[1] - a[1])[0];

  const mostIncidentDay = mostIncidentEntry
    ? { date: mostIncidentEntry[0], count: mostIncidentEntry[1] }
    : null;

  const mostExpensiveDay = mostExpensiveEntry
    ? {
        date: mostExpensiveEntry[0],
        cost: mostExpensiveEntry[1] * 150,
        incident_count: mostExpensiveEntry[1]
      }
    : null;

  return {
    incidents: {
      total: incidents.length,
      combined_total: combinedTotal,
      daily,
      combined_daily: combinedDaily,
      planned_hours_daily: plannedHoursDaily,
      reasons,
      most_incident_day: mostIncidentDay,
      most_expensive_day: mostExpensiveDay
    }
  };
}

async function saveBronze(original, reading) {
  const date = new Date(reading.timestamp);
  const machine = safeName(reading.machine_id);

  const key =
    `readings/${s3DatePath(date)}/machine=${machine}/` +
    `${reading.id}.json`;

  await s3.send(
    new PutObjectCommand({
      Bucket: BUCKETS.bronze,
      Key: key,
      Body: JSON.stringify({
        received_at: new Date().toISOString(),
        original_payload: original,
        validated_reading: reading
      }),
      ContentType: 'application/json'
    })
  );

  if (reading.status !== 'Normal') {
    await s3.send(
      new PutObjectCommand({
        Bucket: BUCKETS.bronze,
        Key: `incidents/${s3DatePath(date)}/${reading.id}.json`,
        Body: JSON.stringify(reading),
        ContentType: 'application/json'
      })
    );
  }

  console.log(`[BRONZE] ${reading.machine_id} - ${reading.status}`);
}

// =====================================================
// PARQUET - GRAVAÇÃO DOS DADOS
// =====================================================

async function saveParquet(bucket, layer, records, schema, fileId = null) {
  if (!records.length) return;

  const filename = `${fileId || crypto.randomUUID()}.parquet`;

  const localFile = path.join(os.tmpdir(), filename);

  const writer = await parquet.ParquetWriter.openFile(
    schema,
    localFile
  );

  try {
    for (const record of records) {
      await writer.appendRow(record);
    }
  } finally {
    await writer.close();
  }

  try {
    const buffer = await fs.readFile(localFile);

    const date = new Date(records[0].timestamp || records[0].period);

    let partitionPath;

    if (layer === 'gold') {
      const localDate = String(records[0].period || '').slice(0, 10);

      if (!/^\d{4}-\d{2}-\d{2}$/.test(localDate)) {
        throw new Error(`Período inválido para particionamento Gold: ${records[0].period}`);
      }

      const [year, month, day] = localDate.split('-');
      partitionPath = `year=${year}/month=${month}/day=${day}`;
    } else {
      partitionPath = s3DatePath(date);
    }

    const key = `${layer}/${partitionPath}/${filename}`;

    await s3.send(
      new PutObjectCommand({
        Bucket: bucket,
        Key: key,
        Body: buffer,
        ContentType: 'application/vnd.apache.parquet'
      })
    );

    console.log(`[${layer.toUpperCase()}] ${records.length} registros gravados`);

  } finally {
    await fs.unlink(localFile).catch(() => {});
  }
}

const silverSchema = new parquet.ParquetSchema({
  id: { type: 'UTF8' },
  machine_id: { type: 'UTF8' },
  timestamp: { type: 'UTF8' },
  vibration: { type: 'DOUBLE' },
  temperature: { type: 'DOUBLE' },
  status: { type: 'UTF8' }
});

const goldSchema = new parquet.ParquetSchema({
  machine_id: { type: 'UTF8' },
  period: { type: 'UTF8' },
  avg_vibration: { type: 'DOUBLE' },
  avg_temperature: { type: 'DOUBLE' },
  incidents: { type: 'INT64' },
  readings: { type: 'INT64' }
});

// =====================================================
// GOLD - AGREGAÇÃO ANALÍTICA
// =====================================================

function aggregateGold(records) {
  const groups = new Map();

  for (const item of records) {
    const date = new Date(item.timestamp);

    if (Number.isNaN(date.getTime())) {
      throw new Error(`Timestamp inválido: ${item.timestamp}`);
    }

    const parts = new Intl.DateTimeFormat('en-CA', {
      timeZone: 'America/Sao_Paulo',
      year: 'numeric',
      month: '2-digit',
      day: '2-digit',
      hour: '2-digit',
      hourCycle: 'h23',
      timeZoneName: 'longOffset',
    }).formatToParts(date);

    const local = Object.fromEntries(
      parts.map(part => [part.type, part.value])
    );

    const offset = local.timeZoneName.replace('GMT', '');

    const period =
      `${local.year}-${local.month}-${local.day}` +
      `T${local.hour}:00:00${offset}`;

    const key = `${item.machine_id}_${period}`;

    if (!groups.has(key)) {
      groups.set(key, {
        machine_id: item.machine_id,
        period,
        vibration: 0,
        temperature: 0,
        incidents: 0,
        readings: 0
      });
    }

    const group = groups.get(key);

    group.vibration += item.vibration;
    group.temperature += item.temperature;
    group.readings++;

    if (item.status !== 'Normal') {
      group.incidents++;
    }
  }

  return [...groups.values()].map(group => ({
    machine_id: group.machine_id,
    period: group.period,
    avg_vibration: group.vibration / group.readings,
    avg_temperature: group.temperature / group.readings,
    incidents: group.incidents,
    readings: group.readings
  }));
}

// =====================================================
// INFLUXDB
// =====================================================

async function saveInflux(reading) {
  const url = process.env.INFLUX_URL;
  const token = process.env.INFLUX_TOKEN;
  const org = process.env.INFLUX_ORG;
  const bucket = process.env.INFLUX_BUCKET;

  if (!url || !token || !org || !bucket) return;

  const escapeTag = value =>
    String(value).replace(/[ ,=]/g, '\$&');

  const escapeFieldString = value =>
    String(value).replace(/\\/g, '\\\\').replace(/"/g, '\\"');

  const fields = [
    `vibration=${reading.vibration}`,
    `temperature=${reading.temperature}`,
    `vibration_threshold=${reading.vibration_threshold}`,
    `temperature_threshold=${reading.temperature_threshold}`,
    `sequence=${reading.sequence}i`,
    `status="${escapeFieldString(reading.status)}"`
  ].join(',');

  const line =
    `machine_sensors,machine=${escapeTag(reading.machine_id)} ` +
    fields + ' ' +
    `${new Date(reading.timestamp).getTime() * 1000000}`;

  const endpoint =
    `${url.replace(/\/$/, '')}/api/v2/write?org=${encodeURIComponent(org)}` +
    `&bucket=${encodeURIComponent(bucket)}` +
    `&precision=ns`;

  const response = await fetch(endpoint, {
    method: 'POST',
    headers: {
      Authorization: `Token ${token}`,
      'Content-Type': 'text/plain'
    },
    body: line
  });

  if (!response.ok) {
    const detail = await response.text().catch(() => '');
    throw new Error(`InfluxDB: ${response.status} ${detail}`.trim());
  }
}

// =====================================================
// SILVER E GOLD - PROCESSAMENTO
// =====================================================

async function getBronzeToSilverManifest() {
  try {
    const manifest = await getS3Json(
      BUCKETS.silver,
      BRONZE_TO_SILVER_MANIFEST
    );

    return new Set(manifest.processed_objects || []);
  } catch (error) {
    if (
      error.name === 'NoSuchKey' ||
      error.$metadata?.httpStatusCode === 404
    ) {
      return new Set();
    }

    throw error;
  }
}

async function saveBronzeToSilverManifest(processedObjects) {
  await s3.send(
    new PutObjectCommand({
      Bucket: BUCKETS.silver,
      Key: BRONZE_TO_SILVER_MANIFEST,
      Body: JSON.stringify({
        processed_objects: [...processedObjects],
        updated_at: new Date().toISOString(),
      }),
      ContentType: 'application/json',
    })
  );
}

let bronzeToSilverProcessing = false;

async function processBronzeToSilver() {
  if (bronzeToSilverProcessing) return;

  bronzeToSilverProcessing = true;

  try {
    const processedObjects = await getBronzeToSilverManifest();
    const bronzeObjects = await listS3Objects(
      BUCKETS.bronze,
      'readings/'
    );

    let manifestChanged = false;

    for (const object of bronzeObjects) {
      if (
        !object.Key ||
        !object.Key.endsWith('.json') ||
        processedObjects.has(object.Key)
      ) {
        continue;
      }

      const bronzeRecord = await getS3Json(
        BUCKETS.bronze,
        object.Key
      );

      const reading = bronzeRecord.validated_reading;

      if (!reading) {
        throw new Error(
          `Leitura validada ausente em ${object.Key}`
        );
      }

      await saveParquet(
        BUCKETS.silver,
        'silver',
        [reading],
        silverSchema,
        crypto.createHash('sha256').update(object.Key).digest('hex')
      );

      processedObjects.add(object.Key);
      manifestChanged = true;

      console.log(`Bronze → Silver: ${object.Key}`);
    }

    if (manifestChanged) {
      await saveBronzeToSilverManifest(processedObjects);
      console.log('Manifesto Bronze → Silver atualizado.');
    }
  } catch (error) {
    console.error('Erro no processamento Bronze → Silver:', error);
    counters.errors++;
  } finally {
    bronzeToSilverProcessing = false;
  }
}


async function getSilverToGoldManifest() {
  try {
    const manifest = await getS3Json(
      BUCKETS.gold,
      SILVER_TO_GOLD_MANIFEST
    );

    return new Set(manifest.processed_objects || []);
  } catch (error) {
    if (
      error.name === 'NoSuchKey' ||
      error.name === 'NotFound' ||
      error.$metadata?.httpStatusCode === 404
    ) {
      return new Set();
    }

    throw error;
  }
}

async function saveSilverToGoldManifest(processedObjects) {
  await s3.send(
    new PutObjectCommand({
      Bucket: BUCKETS.gold,
      Key: SILVER_TO_GOLD_MANIFEST,
      Body: JSON.stringify({
        processed_objects: [...processedObjects],
        updated_at: new Date().toISOString(),
      }),
      ContentType: 'application/json',
    })
  );
}

async function readSilverParquet(objectKey) {
  const response = await s3.send(
    new GetObjectCommand({
      Bucket: BUCKETS.silver,
      Key: objectKey,
    })
  );

  const bytes = await response.Body.transformToByteArray();
  const reader = await parquet.ParquetReader.openBuffer(
    Buffer.from(bytes)
  );

  const records = [];

  try {
    const cursor = reader.getCursor();
    let record;

    while ((record = await cursor.next()) !== null) {
      records.push(record);
    }
  } finally {
    await reader.close();
  }

  return records;
}

let silverToGoldProcessing = false;

async function processSilverToGold() {
  if (silverToGoldProcessing) return;

  silverToGoldProcessing = true;

  try {
    const processedObjects = await getSilverToGoldManifest();

    const silverObjects = (
      await listS3Objects(BUCKETS.silver, 'silver/')
    ).filter(object =>
      object.Key && object.Key.endsWith('.parquet')
    );

    const getObjectFingerprint = object =>
      `${object.Key}::${object.ETag || 'no-etag'}`;

    // Manifestos antigos (somente Key) serão migrados
    // mediante uma consolidação única com o ETag atual.
    const newObjects = silverObjects.filter(
      object => !processedObjects.has(getObjectFingerprint(object))
    );

    if (newObjects.length === 0) return;

    const newKeys = new Set(
      newObjects.map(getObjectFingerprint)
    );

    const recordsByDay = new Map();
    const affectedDays = new Set();

    // Reconstrói os dados a partir de todos os arquivos Silver.
    for (const object of silverObjects) {
      const records = await readSilverParquet(object.Key);

      for (const record of records) {
        const timestamp = String(record.timestamp || '');

        if (!/^\d{4}-\d{2}-\d{2}T/.test(timestamp)) {
          throw new Error(
            `Timestamp inválido no arquivo Silver: ${object.Key}`
          );
        }

        const recordDate = new Date(timestamp);

        if (Number.isNaN(recordDate.getTime())) {
          throw new Error(
            `Timestamp inválido no arquivo Silver: ${object.Key}`
          );
        }

        const dateParts = new Intl.DateTimeFormat('en-CA', {
          timeZone: 'America/Sao_Paulo',
          year: 'numeric',
          month: '2-digit',
          day: '2-digit',
        }).formatToParts(recordDate);

        const localDate = Object.fromEntries(
          dateParts.map(part => [part.type, part.value])
        );

        const day =
          `${localDate.year}-${localDate.month}-${localDate.day}`;

        if (!recordsByDay.has(day)) {
          recordsByDay.set(day, []);
        }

        recordsByDay.get(day).push(record);

        if (newKeys.has(object.Key)) {
          affectedDays.add(day);
        }
      }
    }

    // Recalcula os dias afetados usando todos os registros Silver.
    for (const day of affectedDays) {
      const dailyRecords = recordsByDay.get(day) || [];
      const aggregated = aggregateGold(dailyRecords);

      if (aggregated.length === 0) continue;

      const fileId = crypto
        .createHash('sha256')
        .update(`gold-${day}`)
        .digest('hex');

      await saveParquet(
        BUCKETS.gold,
        'gold',
        aggregated,
        goldSchema,
        fileId
      );

      console.log(
        `Silver → Gold: ${day} (${aggregated.length} agregações)`
      );
    }

    // Só confirma os arquivos depois de concluir todas as gravações.
    for (const object of newObjects) {
      processedObjects.add(getObjectFingerprint(object));
    }

    await saveSilverToGoldManifest(processedObjects);

  } catch (error) {
    console.error('Erro no processamento Silver → Gold:', error);
    counters.errors++;
  } finally {
    silverToGoldProcessing = false;
  }
}

async function processBatch() {
  if (processing || sensorBuffer.length === 0) return;

  processing = true;

  try {
    const batch = sensorBuffer.splice(0, sensorBuffer.length);

    // As leituras já foram persistidas na Bronze pelo consumidor MQTT.
    // Silver e Gold são processadas exclusivamente pelos seus próprios ciclos.
    counters.processed += batch.length;
  } finally {
    processing = false;
  }
}

// =====================================================
// RECEBIMENTO MQTT
// =====================================================

function initializeMQTT() {
  const url = process.env.MQTT_URL || 'mqtt://127.0.0.1:1883';

  mqttClient = mqtt.connect(url, {
    reconnectPeriod: 5000,
    connectTimeout: 10000
  });

  mqttClient.on('connect', () => {
    console.log('[MQTT] Conectado');

    mqttClient.subscribe(
      process.env.MQTT_TOPIC || 'fabrica/+/telemetria'
    );
  });

  mqttClient.on('message', async (topic, message) => {
    try {
      const original = JSON.parse(message.toString());

      const reading = validateReading(original);

      counters.received++;

      await saveBronze(original, reading);

      if (reading.status !== 'Normal') {
        counters.incidents++;
      }

      sensorBuffer.push(reading);

      const machine = reading.machine_id;

      const current = machineMetrics.get(machine) || {
        readings: 0,
        incidents: 0,
        totalVibration: 0,
        totalTemperature: 0,
        lastStatus: 'Normal'
      };

      current.readings++;
      current.totalVibration += reading.vibration;
      current.totalTemperature += reading.temperature;
      current.lastStatus = reading.status;

      if (reading.status !== 'Normal') {
        current.incidents++;
      }

      machineMetrics.set(machine, current);

      try {
        await saveInflux(reading);
      } catch (error) {
        console.error('[INFLUX]', error.message);
      }

      const batchSize = Number(process.env.BATCH_SIZE || 100);

      if (sensorBuffer.length >= batchSize) {
        await processBatch();
      }

    } catch (error) {
      counters.errors++;
      console.error('[MQTT] Mensagem rejeitada:', error.message);
    }
  });

  mqttClient.on('error', error => {
    console.error('[MQTT] Erro:', error.message);
  });
}

// =====================================================

// =====================================================
// CONSULTA OPERACIONAL - INFLUXDB
// =====================================================

function parseInfluxCsvLine(line) {
  const values = [];
  let value = '';
  let quoted = false;

  for (let i = 0; i < line.length; i++) {
    const char = line[i];

    if (char === '"') {
      if (quoted && line[i + 1] === '"') {
        value += '"';
        i++;
      } else {
        quoted = !quoted;
      }
    } else if (char === ',' && !quoted) {
      values.push(value);
      value = '';
    } else {
      value += char;
    }
  }

  values.push(value);
  return values;
}

async function queryInfluxSamples(machine, range, limit) {
  const url = process.env.INFLUX_URL;
  const token = process.env.INFLUX_TOKEN;
  const org = process.env.INFLUX_ORG;
  const bucket = process.env.INFLUX_BUCKET;

  if (!url || !token || !org || !bucket) {
    throw new Error('Configura??o de consulta do InfluxDB incompleta.');
  }

  const query = `
from(bucket: "${bucket}")
  |> range(start: -${range})
  |> filter(fn: (r) =>
    r._measurement == "machine_sensors" and
    r.machine == "${machine}" and
    (r._field == "vibration" or
     r._field == "temperature" or
     r._field == "status" or
     r._field == "sequence" or
     r._field == "vibration_threshold" or
     r._field == "temperature_threshold")
  )
  |> pivot(
    rowKey: ["_time", "machine"],
    columnKey: ["_field"],
    valueColumn: "_value"
  )
  |> sort(columns: ["_time"], desc: true)
  |> limit(n: ${limit})
  |> sort(columns: ["_time"])
  |> keep(columns: [
    "_time", "machine", "vibration", "temperature",
    "status", "sequence", "vibration_threshold",
    "temperature_threshold"
  ])
`;

  const endpoint =
    `${url.replace(/\/$/, '')}/api/v2/query?org=${encodeURIComponent(org)}`;

  const response = await fetch(endpoint, {
    method: 'POST',
    headers: {
      Authorization: `Token ${token}`,
      'Content-Type': 'application/vnd.flux',
      Accept: 'text/csv'
    },
    body: query
  });

  const csv = await response.text();

  if (!response.ok) {
    throw new Error(`InfluxDB consulta ${response.status}: ${csv.slice(0, 500)}`);
  }

  const lines = csv.split(/\r?\n/).filter(line => line.trim() !== '');
  const records = [];
  let headers = null;

  for (const line of lines) {
    if (line.startsWith('#')) continue;

    const values = parseInfluxCsvLine(line);

    // O InfluxDB pode devolver cabe?alhos separados por tabela.
    if (values.includes('_time') && values.includes('vibration')) {
      headers = values;
      continue;
    }

    if (!headers || values.length !== headers.length) continue;

    const row = Object.fromEntries(
      headers.map((header, index) => [header, values[index] ?? ''])
    );

    const timestamp = row._time;
    const vibration = Number(row.vibration);
    const temperature = Number(row.temperature);

    if (
      !timestamp ||
      !Number.isFinite(vibration) ||
      !Number.isFinite(temperature)
    ) {
      continue;
    }

    records.push({
      timestamp,
      sequence: Number(row.sequence),
      vibration,
      temperature,
      vibration_threshold: Number(row.vibration_threshold),
      temperature_threshold: Number(row.temperature_threshold),
      status: row.status || ''
    });
  }
  return records;
}

async function queryInfluxSampleCount(machine, range) {
  const url = process.env.INFLUX_URL;
  const token = process.env.INFLUX_TOKEN;
  const org = process.env.INFLUX_ORG;
  const bucket = process.env.INFLUX_BUCKET;

  if (!url || !token || !org || !bucket) {
    throw new Error('Configura??o de consulta do InfluxDB incompleta.');
  }

  const query = `
from(bucket: "${bucket}")
  |> range(start: -${range})
  |> filter(fn: (r) =>
    r._measurement == "machine_sensors" and
    r.machine == "${machine}" and
    r._field == "vibration"
  )
  |> group()
  |> count(column: "_value")
  |> keep(columns: ["_value"])
`;

  const endpoint =
    `${url.replace(/\/$/, '')}/api/v2/query?org=${encodeURIComponent(org)}`;

  const response = await fetch(endpoint, {
    method: 'POST',
    headers: {
      Authorization: `Token ${token}`,
      'Content-Type': 'application/vnd.flux',
      Accept: 'text/csv'
    },
    body: query
  });

  const csv = await response.text();

  if (!response.ok) {
    throw new Error(`InfluxDB contagem ${response.status}: ${csv.slice(0, 500)}`);
  }

  const lines = csv.split(/\r?\n/).filter(line => line.trim() !== '');
  let headers = null;

  for (const line of lines) {
    if (line.startsWith('#')) continue;

    const values = parseInfluxCsvLine(line);

    if (values.includes('_value')) {
      headers = values;
      continue;
    }

    if (!headers || values.length !== headers.length) continue;

    const row = Object.fromEntries(
      headers.map((header, index) => [header, values[index] ?? ''])
    );

    const count = Number(row._value);
    if (Number.isSafeInteger(count) && count >= 0) return count;
  }

  return 0;
}

function normalizeInfluxSample(sample, index) {
  return {
    ...sample,
    sequence: Number.isSafeInteger(sample.sequence) && sample.sequence > 0
      ? sample.sequence
      : index + 1,
    vibration_threshold: Number.isFinite(sample.vibration_threshold)
      ? sample.vibration_threshold
      : 1.2,
    temperature_threshold: Number.isFinite(sample.temperature_threshold)
      ? sample.temperature_threshold
      : 38
  };
}

function validateDashboardMachine(value) {
  return /^pick-and-place-(0[1-9]|10)$/.test(String(value || ''));
}

// ?ltimas 60 leituras da m?quina selecionada
app.get('/api/sensors/sample', async (req, res) => {
  try {
    const machine = String(req.query.machine || '');

    if (!validateDashboardMachine(machine)) {
      return res.status(400).json({
        error: 'M?quina inv?lida.'
      });
    }

    const [records, totalSamples] = await Promise.all([
      queryInfluxSamples(machine, '24h', 60),
      queryInfluxSampleCount(machine, '24h')
    ]);
    const samples = records.map(normalizeInfluxSample);

    return res.json({
      machine,
      samples,
      total_samples: totalSamples
    });
  } catch (error) {
    console.error('[API SENSOR SAMPLE]', error.message);

    return res.status(502).json({
      error: 'N?o foi poss?vel consultar as amostras no InfluxDB.'
    });
  }
});

// Leituras dos ?ltimos 10 minutos da m?quina selecionada
app.get('/api/sensors/minute-samples', async (req, res) => {
  try {
    const machine = String(req.query.machine || '');

    if (!validateDashboardMachine(machine)) {
      return res.status(400).json({
        error: 'M?quina inv?lida.'
      });
    }

    const records = await queryInfluxSamples(machine, '10m', 1000);

    return res.json({
      machine,
      samples: records.map(sample => ({
        timestamp: sample.timestamp,
        temperature: sample.temperature,
        vibration: sample.vibration
      }))
    });
  } catch (error) {
    console.error('[API MINUTE SAMPLES]', error.message);

    return res.status(502).json({
      error: 'N?o foi poss?vel consultar as amostras por minuto.'
    });
  }
});


// API PARA O DASHBOARD
// =====================================================

app.get('/api/incidents', async (req, res) => {
  try {
    const date = getSaoPauloDate();
    const incidents = await getIncidentsForDate(date);

    res.json({
      date,
      incidents
    });
  } catch (error) {
    console.error('[API INCIDENTS]', error);

    res.status(500).json({
      error: 'Erro ao consultar incidentes.'
    });
  }
});

app.get('/api/alerts/count', async (req, res) => {
  try {
    const date = getSaoPauloDate();
    const incidents = await getIncidentsForDate(date);

    res.json({
      count: incidents.length,
      incidents: incidents.slice(0, 10).map(incident => ({
        timestamp: incident.timestamp,
        machine_name: incident.machine_name,
        reason: incident.reason
      }))
    });
  } catch (error) {
    console.error('[API ALERTS COUNT]', error);

    res.status(500).json({
      error: 'Erro ao consultar contagem de incidentes.'
    });
  }
});

app.get('/api/management', async (req, res) => {
  try {
    const periods = {
      '24h': 24 * 60 * 60 * 1000,
      '7d': 7 * 24 * 60 * 60 * 1000,
      '30d': 30 * 24 * 60 * 60 * 1000,
      '90d': 90 * 24 * 60 * 60 * 1000
    };

    const period = req.query.period || '7d';

    if (!Object.hasOwn(periods, period)) {
      return res.status(400).json({
        error: 'Período inválido. Utilize 24h, 7d, 30d ou 90d.'
      });
    }

    const endTime = new Date();
    const startTime = new Date(endTime.getTime() - periods[period]);

    const incidents = await getIncidentsBetween(startTime, endTime);

    const report = buildManagementReport(
      incidents,
      startTime,
      endTime
    );

    return res.json({
      period,
      start: startTime.toISOString(),
      end: endTime.toISOString(),
      ...report
    });
  } catch (error) {
    console.error('Erro ao gerar relatório gerencial:', error);

    return res.status(500).json({
      error: 'Não foi possível gerar o relatório gerencial.'
    });
  }
});

app.get('/api/system/status', (req, res) => {
  res.json({
    active: mqttClient?.connected === true
  });
});

app.get('/api/health', (req, res) => {
  res.json({
    status: 'online',
    aws_region: REGION,
    buckets: BUCKETS,
    mqtt_connected: mqttClient?.connected || false,
    buffered_readings: sensorBuffer.length,
    timestamp: new Date().toISOString()
  });
});

app.get('/api/metrics', (req, res) => {
  const machines = [...machineMetrics.entries()].map(
    ([machine_id, data]) => ({
      machine_id,
      readings: data.readings,
      incidents: data.incidents,
      avg_vibration:
        data.readings ? data.totalVibration / data.readings : 0,
      avg_temperature:
        data.readings ? data.totalTemperature / data.readings : 0,
      last_status: data.lastStatus
    })
  );

  res.json({
    counters,
    total_machines: machines.length,
    machines
  });
});

// Cadastro de configuração de máquina
app.post('/api/configurations', async (req, res) => {
  try {
    const machine = safeName(req.body.machine_id);

    if (!req.body.machine_id) {
      return res.status(400).json({
        error: 'machine_id obrigatório'
      });
    }

    const key =
      `configurations/${machine}/${Date.now()}.json`;

    await s3.send(
      new PutObjectCommand({
        Bucket: BUCKETS.bronze,
        Key: key,
        Body: JSON.stringify({
          ...req.body,
          updated_at: new Date().toISOString()
        }),
        ContentType: 'application/json'
      })
    );

    res.status(201).json({
      message: 'Configuração armazenada',
      bucket: BUCKETS.bronze,
      key
    });

  } catch (error) {
    res.status(500).json({ error: error.message });
  }
});

// =====================================================
// INICIALIZAÇÃO
// =====================================================

async function start() {
  try {
    // Modo isolado para testar as APIs sem iniciar consumidores
    // MQTT, infraestrutura AWS ou ciclos do Lakehouse.
    if (process.env.API_ONLY === 'true') {
      app.listen(PORT, '127.0.0.1', () => {
        console.log(`[API ONLY] API dispon?vel em http://localhost:${PORT}`);
        console.log('[API ONLY] MQTT e processamento Lakehouse desativados.');
      });
      return;
    }

    await initializeInfrastructure();

    initializeMQTT();

    app.listen(PORT, '0.0.0.0', () => {
      console.log(`API disponível na porta ${PORT}`);
      console.log('Lakehouse iniciado!');
    });

    // Processa lotes menores a cada 15 segundos
    const batchInterval = setInterval(() => {
      processBatch().catch(console.error);
    }, 15000);

    // Ciclo coordenado: Bronze → Silver → Gold
    let lakehouseTask = null;

    const lakehouseInterval = setInterval(() => {
      if (lakehouseTask) return;

      lakehouseTask = (async () => {
        console.log('[LAKEHOUSE] Iniciando ciclo de processamento...');

        try {
          await processBronzeToSilver();
        } catch (error) {
          console.error('[BRONZE → SILVER] Falha no ciclo:', error);
        }

        try {
          await processSilverToGold();
        } catch (error) {
          console.error('[SILVER → GOLD] Falha no ciclo:', error);
        }

        console.log('[LAKEHOUSE] Ciclo de processamento concluído.');
      })().finally(() => {
        lakehouseTask = null;
      });
    }, 60000);

    // Encerramento controlado
    let shuttingDown = false;

    const shutdown = async () => {
      if (shuttingDown) return;
      shuttingDown = true;

      console.log('Encerrando aplicação...');

      if (mqttClient) {
        mqttClient.end();
      }

      clearInterval(batchInterval);
      clearInterval(lakehouseInterval);

      await processBatch();

      if (lakehouseTask) {
        await lakehouseTask;
      }

      process.exit(0);
    };

    process.on('SIGINT', shutdown);
    process.on('SIGTERM', shutdown);

  } catch (error) {
    console.error('Falha na inicialização:', error);
    process.exit(1);
  }
}

start();
