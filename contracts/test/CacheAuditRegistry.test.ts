import { expect } from "chai";
import type { Contract } from "ethers";
import { network } from "hardhat";

function asSigner(contract: Contract, signer: Parameters<Contract["connect"]>[0]): Contract {
  return contract.connect(signer) as Contract;
}

describe("CacheAuditRegistry", function () {
  let connection: Awaited<ReturnType<typeof network.create>>;

  before(async function () {
    connection = await network.create();
  });

  async function deployAuditFixture() {
    const { ethers } = connection;
    const [deployer, admin, pauser, oracle, newOracle, otherUser] =
      await ethers.getSigners();

    const audit = await ethers.deployContract("CacheAuditRegistry", [
      admin.address,
      pauser.address,
      oracle.address,
    ]);

    const modelVersion = ethers.encodeBytes32String("lgbm-v1.0.0");
    const modelVersion2 = ethers.encodeBytes32String("rf-v1.0.0");
    const inputDataHash = ethers.sha256(ethers.toUtf8Bytes("features-2026-10-19"));
    const reportHash = ethers.sha256(ethers.toUtf8Bytes("report-image-1-2026-10-19"));
    const reportHash2 = ethers.sha256(ethers.toUtf8Bytes("report-image-2-2026-10-19"));
    const reportURI = "ipfs://bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi";
    const reportURI2 = "ipfs://bafybeihkoviema7g3gxyt6la7vd5ho32ictqbilu3wnlo3rs7ewhnp7lly";

    const now = await connection.networkHelpers.time.latest();
    const sampleInput = {
      imageId: 1n,
      modelVersion,
      inputDataHash,
      reportHash,
      periodStart: BigInt(now - 86400),
      periodEnd: BigInt(now),
      predictedRequestsScaled: 1245n, // 12.45 predicted requests
      shouldCache: true,
      reportURI,
    };

    return {
      ethers,
      audit,
      deployer,
      admin,
      pauser,
      oracle,
      newOracle,
      otherUser,
      modelVersion,
      modelVersion2,
      inputDataHash,
      reportHash,
      reportHash2,
      reportURI,
      reportURI2,
      now,
      sampleInput,
    };
  }

  describe("Deployment and initial roles (CA-01, CA-02)", function () {
    it("CA-01: initializes admin, pauser, single active oracle, constants, and zero audits", async function () {
      const { audit, deployer, admin, pauser, oracle } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      const defaultAdminRole = await audit.DEFAULT_ADMIN_ROLE();
      const pauserRole = await audit.PAUSER_ROLE();
      const oracleRole = await audit.ORACLE_ROLE();

      expect(await audit.hasRole(defaultAdminRole, admin.address)).to.equal(true);
      expect(await audit.hasRole(pauserRole, pauser.address)).to.equal(true);
      expect(await audit.hasRole(oracleRole, oracle.address)).to.equal(true);
      expect(await audit.hasRole(oracleRole, admin.address)).to.equal(false);
      expect(await audit.hasRole(oracleRole, pauser.address)).to.equal(false);
      expect(await audit.hasRole(defaultAdminRole, deployer.address)).to.equal(false);

      expect(await audit.activeOracle()).to.equal(oracle.address);
      expect(await audit.totalAudits()).to.equal(0n);
      expect(await audit.paused()).to.equal(false);
      expect(await audit.PREDICTION_SCALE()).to.equal(100n);
      expect(await audit.MAX_REPORT_URI_LENGTH()).to.equal(256n);
    });

    it("CA-02: reverts with InvalidAddress when admin, pauser, or initialOracle is zero", async function () {
      const { ethers, audit, admin, pauser, oracle } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      await expect(
        ethers.deployContract("CacheAuditRegistry", [
          ethers.ZeroAddress,
          pauser.address,
          oracle.address,
        ]),
      ).to.be.revertedWithCustomError(audit, "InvalidAddress");

      await expect(
        ethers.deployContract("CacheAuditRegistry", [
          admin.address,
          ethers.ZeroAddress,
          oracle.address,
        ]),
      ).to.be.revertedWithCustomError(audit, "InvalidAddress");

      await expect(
        ethers.deployContract("CacheAuditRegistry", [
          admin.address,
          pauser.address,
          ethers.ZeroAddress,
        ]),
      ).to.be.revertedWithCustomError(audit, "InvalidAddress");
    });
  });

  describe("Publishing audits and model versions (CA-03, CA-04)", function () {
    it("CA-03a: publishes an audit record, stores all fields, registers model version, and emits events", async function () {
      const { audit, oracle, modelVersion, sampleInput } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      const tx = await asSigner(audit, oracle).publishAudit(sampleInput);
      const receipt = await tx.wait();
      const block = await connection.ethers.provider.getBlock(receipt!.blockNumber);

      await expect(tx)
        .to.emit(audit, "ModelVersionRegistered")
        .withArgs(modelVersion);
      await expect(tx)
        .to.emit(audit, "AuditPublished")
        .withArgs(
          1n,
          sampleInput.imageId,
          sampleInput.modelVersion,
          sampleInput.inputDataHash,
          sampleInput.reportHash,
          sampleInput.predictedRequestsScaled,
          sampleInput.shouldCache,
          oracle.address,
        );

      const record = await audit.getAudit(1n);
      expect(record.imageId).to.equal(sampleInput.imageId);
      expect(record.modelVersion).to.equal(sampleInput.modelVersion);
      expect(record.inputDataHash).to.equal(sampleInput.inputDataHash);
      expect(record.reportHash).to.equal(sampleInput.reportHash);
      expect(record.periodStart).to.equal(sampleInput.periodStart);
      expect(record.periodEnd).to.equal(sampleInput.periodEnd);
      expect(record.predictedRequestsScaled).to.equal(sampleInput.predictedRequestsScaled);
      expect(record.shouldCache).to.equal(sampleInput.shouldCache);
      expect(record.oracle).to.equal(oracle.address);
      expect(record.publishedAt).to.equal(BigInt(block!.timestamp));
      expect(record.reportURI).to.equal(sampleInput.reportURI);

      expect(await audit.getAuditId(sampleInput.reportHash)).to.equal(1n);
      expect(await audit.isModelRegistered(modelVersion)).to.equal(true);
      expect(await audit.totalAudits()).to.equal(1n);
    });

    it("CA-03b: accepts zero forecast, shouldCache=false, future forecast period, and multiple images sharing cycle metadata", async function () {
      const { audit, oracle, now, sampleInput, reportHash2, reportURI2 } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      const futureStart = BigInt(now + 3600);
      const futureEnd = BigInt(now + 3600 + 86400);

      const forecastImage1 = {
        ...sampleInput,
        imageId: 10n,
        periodStart: futureStart,
        periodEnd: futureEnd,
        predictedRequestsScaled: 0n,
        shouldCache: false,
      };
      const forecastImage2 = {
        ...sampleInput,
        imageId: 25n,
        periodStart: futureStart,
        periodEnd: futureEnd,
        reportHash: reportHash2,
        reportURI: reportURI2,
        predictedRequestsScaled: 3500n,
        shouldCache: true,
      };

      await asSigner(audit, oracle).publishAudit(forecastImage1);
      await asSigner(audit, oracle).publishAudit(forecastImage2);

      const rec1 = await audit.getAudit(1n);
      const rec2 = await audit.getAudit(2n);

      expect(rec1.imageId).to.equal(10n);
      expect(rec1.predictedRequestsScaled).to.equal(0n);
      expect(rec1.shouldCache).to.equal(false);
      expect(rec1.periodStart).to.equal(futureStart);
      expect(rec1.periodEnd).to.equal(futureEnd);

      expect(rec2.imageId).to.equal(25n);
      expect(rec2.inputDataHash).to.equal(rec1.inputDataHash);
      expect(rec2.modelVersion).to.equal(rec1.modelVersion);
      expect(rec2.reportHash).to.equal(reportHash2);
      expect(await audit.totalAudits()).to.equal(2n);
    });

    it("CA-04: does not re-emit ModelVersionRegistered on subsequent publications of the same model version", async function () {
      const { audit, oracle, modelVersion2, sampleInput, reportHash2, reportURI2 } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      await asSigner(audit, oracle).publishAudit(sampleInput);

      const secondSameModel = {
        ...sampleInput,
        imageId: 2n,
        reportHash: reportHash2,
        reportURI: reportURI2,
      };

      const tx2 = await asSigner(audit, oracle).publishAudit(secondSameModel);
      await expect(tx2).to.not.emit(audit, "ModelVersionRegistered");
      await expect(tx2)
        .to.emit(audit, "AuditPublished")
        .withArgs(
          2n,
          2n,
          sampleInput.modelVersion,
          sampleInput.inputDataHash,
          reportHash2,
          sampleInput.predictedRequestsScaled,
          sampleInput.shouldCache,
          oracle.address,
        );

      // Publishing a different model version emits ModelVersionRegistered once for it
      const reportHash3 = connection.ethers.sha256(
        connection.ethers.toUtf8Bytes("report-model-2"),
      );
      await expect(
        asSigner(audit, oracle).publishAudit({
          ...sampleInput,
          modelVersion: modelVersion2,
          reportHash: reportHash3,
        }),
      )
        .to.emit(audit, "ModelVersionRegistered")
        .withArgs(modelVersion2);

      expect(await audit.isModelRegistered(modelVersion2)).to.equal(true);
      expect(await audit.totalAudits()).to.equal(3n);
    });
  });

  describe("Negative publication checks (CA-05, CA-06, CA-07)", function () {
    it("CA-05: rejects publishAudit from accounts without ORACLE_ROLE (including admin and pauser)", async function () {
      const { audit, admin, pauser, otherUser, sampleInput } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      const oracleRole = await audit.ORACLE_ROLE();
      for (const unauthorized of [otherUser, admin, pauser]) {
        await expect(asSigner(audit, unauthorized).publishAudit(sampleInput))
          .to.be.revertedWithCustomError(audit, "AccessControlUnauthorizedAccount")
          .withArgs(unauthorized.address, oracleRole);
      }

      expect(await audit.totalAudits()).to.equal(0n);
      expect(await audit.isModelRegistered(sampleInput.modelVersion)).to.equal(false);
    });

    it("CA-06a: rejects zero imageId, modelVersion, inputDataHash, or reportHash with InvalidReport", async function () {
      const { ethers, audit, oracle, sampleInput } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      const invalidPayloads = [
        { ...sampleInput, imageId: 0n },
        { ...sampleInput, modelVersion: ethers.ZeroHash },
        { ...sampleInput, inputDataHash: ethers.ZeroHash },
        { ...sampleInput, reportHash: ethers.ZeroHash },
      ];

      for (const payload of invalidPayloads) {
        await expect(
          asSigner(audit, oracle).publishAudit(payload),
        ).to.be.revertedWithCustomError(audit, "InvalidReport");
      }

      expect(await audit.totalAudits()).to.equal(0n);
    });

    it("CA-06b: validates reportURI length and forecast period bounds without altering state on revert", async function () {
      const { audit, oracle, sampleInput } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      const maxUriLen = Number(await audit.MAX_REPORT_URI_LENGTH());
      const exactMaxUri = "u".repeat(maxUriLen);
      const tooLongUri = "u".repeat(maxUriLen + 1);

      const invalidPayloads = [
        { ...sampleInput, reportURI: "" },
        { ...sampleInput, reportURI: tooLongUri },
        { ...sampleInput, periodStart: 0n },
        { ...sampleInput, periodEnd: sampleInput.periodStart },
        { ...sampleInput, periodEnd: sampleInput.periodStart - 1n },
      ];

      for (const payload of invalidPayloads) {
        await expect(
          asSigner(audit, oracle).publishAudit(payload),
        ).to.be.revertedWithCustomError(audit, "InvalidReport");
      }
      expect(await audit.totalAudits()).to.equal(0n);

      // Boundary check: reportURI of exact MAX_REPORT_URI_LENGTH is accepted
      await asSigner(audit, oracle).publishAudit({
        ...sampleInput,
        reportURI: exactMaxUri,
      });
      expect(await audit.totalAudits()).to.equal(1n);
    });

    it("CA-07: rejects duplicate reportHash with DuplicateReport without altering state", async function () {
      const { audit, oracle, sampleInput } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      await asSigner(audit, oracle).publishAudit(sampleInput);

      await expect(
        asSigner(audit, oracle).publishAudit({
          ...sampleInput,
          imageId: 99n,
        }),
      )
        .to.be.revertedWithCustomError(audit, "DuplicateReport")
        .withArgs(sampleInput.reportHash);

      expect(await audit.totalAudits()).to.equal(1n);
      expect((await audit.getAudit(1n)).imageId).to.equal(sampleInput.imageId);
    });
  });

  describe("Atomic oracle replacement and role invariant protection (CA-08, CA-09, CA-10)", function () {
    it("CA-08: atomically replaces oracle, blocks old oracle, enables new oracle, and preserves historical audits", async function () {
      const { audit, admin, oracle, newOracle, sampleInput, reportHash2, reportURI2 } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      const oracleRole = await audit.ORACLE_ROLE();
      await asSigner(audit, oracle).publishAudit(sampleInput);

      await expect(asSigner(audit, admin).replaceOracle(newOracle.address))
        .to.emit(audit, "OracleReplaced")
        .withArgs(oracle.address, newOracle.address, admin.address);

      expect(await audit.activeOracle()).to.equal(newOracle.address);
      expect(await audit.hasRole(oracleRole, oracle.address)).to.equal(false);
      expect(await audit.hasRole(oracleRole, newOracle.address)).to.equal(true);

      const nextReport = {
        ...sampleInput,
        imageId: 2n,
        reportHash: reportHash2,
        reportURI: reportURI2,
      };

      // Previous oracle can no longer publish
      await expect(asSigner(audit, oracle).publishAudit(nextReport))
        .to.be.revertedWithCustomError(audit, "AccessControlUnauthorizedAccount")
        .withArgs(oracle.address, oracleRole);

      // New oracle publishes successfully
      await asSigner(audit, newOracle).publishAudit(nextReport);

      // Historical record remains immutable with the previous oracle address
      const oldRec = await audit.getAudit(1n);
      const newRec = await audit.getAudit(2n);
      expect(oldRec.oracle).to.equal(oracle.address);
      expect(newRec.oracle).to.equal(newOracle.address);
      expect(await audit.totalAudits()).to.equal(2n);
    });

    it("CA-09: rejects replaceOracle from non-admin, zero address, or current active oracle", async function () {
      const { ethers, audit, admin, pauser, oracle, newOracle, otherUser } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      const defaultAdminRole = await audit.DEFAULT_ADMIN_ROLE();
      for (const unauthorized of [otherUser, pauser, oracle]) {
        await expect(asSigner(audit, unauthorized).replaceOracle(newOracle.address))
          .to.be.revertedWithCustomError(audit, "AccessControlUnauthorizedAccount")
          .withArgs(unauthorized.address, defaultAdminRole);
      }

      await expect(
        asSigner(audit, admin).replaceOracle(ethers.ZeroAddress),
      ).to.be.revertedWithCustomError(audit, "InvalidAddress");

      await expect(asSigner(audit, admin).replaceOracle(oracle.address))
        .to.be.revertedWithCustomError(audit, "SameOracleAddress")
        .withArgs(oracle.address);

      expect(await audit.activeOracle()).to.equal(oracle.address);
    });

    it("CA-10a: blocks grantRole, revokeRole, and renounceRole for ORACLE_ROLE to protect the single-oracle invariant", async function () {
      const { audit, admin, oracle, newOracle } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      const oracleRole = await audit.ORACLE_ROLE();

      await expect(
        asSigner(audit, admin).grantRole(oracleRole, newOracle.address),
      ).to.be.revertedWithCustomError(audit, "UseOracleManagementFunctions");

      await expect(
        asSigner(audit, admin).revokeRole(oracleRole, oracle.address),
      ).to.be.revertedWithCustomError(audit, "UseOracleManagementFunctions");

      await expect(
        asSigner(audit, oracle).renounceRole(oracleRole, oracle.address),
      ).to.be.revertedWithCustomError(audit, "UseOracleManagementFunctions");

      expect(await audit.activeOracle()).to.equal(oracle.address);
      expect(await audit.hasRole(oracleRole, oracle.address)).to.equal(true);
      expect(await audit.hasRole(oracleRole, newOracle.address)).to.equal(false);
    });

    it("CA-10b: preserves standard AccessControl management for non-oracle roles", async function () {
      const { audit, admin, pauser, otherUser } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      const pauserRole = await audit.PAUSER_ROLE();

      await expect(asSigner(audit, admin).grantRole(pauserRole, otherUser.address))
        .to.emit(audit, "RoleGranted")
        .withArgs(pauserRole, otherUser.address, admin.address);
      expect(await audit.hasRole(pauserRole, otherUser.address)).to.equal(true);

      await expect(asSigner(audit, admin).revokeRole(pauserRole, otherUser.address))
        .to.emit(audit, "RoleRevoked")
        .withArgs(pauserRole, otherUser.address, admin.address);
      expect(await audit.hasRole(pauserRole, otherUser.address)).to.equal(false);

      await expect(asSigner(audit, pauser).renounceRole(pauserRole, pauser.address))
        .to.emit(audit, "RoleRevoked")
        .withArgs(pauserRole, pauser.address, pauser.address);
      expect(await audit.hasRole(pauserRole, pauser.address)).to.equal(false);
    });
  });

  describe("Emergency pause and read edge cases (CA-11)", function () {
    it("CA-11a: blocks publishAudit during pause, keeps reads and replaceOracle open, and resumes on unpause", async function () {
      const { audit, admin, pauser, oracle, newOracle, sampleInput, reportHash2, reportURI2 } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      await asSigner(audit, oracle).publishAudit(sampleInput);

      await expect(asSigner(audit, pauser).pause())
        .to.emit(audit, "Paused")
        .withArgs(pauser.address);

      const nextReport = {
        ...sampleInput,
        imageId: 2n,
        reportHash: reportHash2,
        reportURI: reportURI2,
      };

      await expect(
        asSigner(audit, oracle).publishAudit(nextReport),
      ).to.be.revertedWithCustomError(audit, "EnforcedPause");

      // Existing records remain readable and untouched during pause
      expect((await audit.getAudit(1n)).reportHash).to.equal(sampleInput.reportHash);
      expect(await audit.getAuditId(sampleInput.reportHash)).to.equal(1n);
      expect(await audit.totalAudits()).to.equal(1n);

      // Incident response: admin rotates oracle while paused
      await expect(asSigner(audit, admin).replaceOracle(newOracle.address))
        .to.emit(audit, "OracleReplaced")
        .withArgs(oracle.address, newOracle.address, admin.address);

      // Still paused: even new oracle cannot publish until unpaused
      await expect(
        asSigner(audit, newOracle).publishAudit(nextReport),
      ).to.be.revertedWithCustomError(audit, "EnforcedPause");

      await expect(asSigner(audit, pauser).unpause())
        .to.emit(audit, "Unpaused")
        .withArgs(pauser.address);

      // After unpause, new oracle publishes successfully
      await asSigner(audit, newOracle).publishAudit(nextReport);
      expect(await audit.totalAudits()).to.equal(2n);
      expect((await audit.getAudit(2n)).oracle).to.equal(newOracle.address);
    });

    it("CA-11b: rejects unauthorized pause/unpause and handles unknown audit IDs and hashes", async function () {
      const { ethers, audit, admin, pauser, oracle, otherUser } =
        await connection.networkHelpers.loadFixture(deployAuditFixture);

      const pauserRole = await audit.PAUSER_ROLE();

      for (const unauthorized of [admin, oracle, otherUser]) {
        await expect(asSigner(audit, unauthorized).pause())
          .to.be.revertedWithCustomError(audit, "AccessControlUnauthorizedAccount")
          .withArgs(unauthorized.address, pauserRole);
      }

      await asSigner(audit, pauser).pause();
      for (const unauthorized of [admin, oracle, otherUser]) {
        await expect(asSigner(audit, unauthorized).unpause())
          .to.be.revertedWithCustomError(audit, "AccessControlUnauthorizedAccount")
          .withArgs(unauthorized.address, pauserRole);
      }

      // Unknown audit IDs revert AuditNotFound; unknown hash/model return 0/false
      for (const missingId of [0n, 1n, 999n]) {
        await expect(audit.getAudit(missingId))
          .to.be.revertedWithCustomError(audit, "AuditNotFound")
          .withArgs(missingId);
      }

      const unknownHash = ethers.sha256(ethers.toUtf8Bytes("missing"));
      const unknownModel = ethers.encodeBytes32String("unknown-v0");
      expect(await audit.getAuditId(unknownHash)).to.equal(0n);
      expect(await audit.isModelRegistered(unknownModel)).to.equal(false);
    });
  });
});
