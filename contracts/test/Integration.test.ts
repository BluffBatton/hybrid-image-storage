import { expect } from "chai";
import type { Contract } from "ethers";
import { network } from "hardhat";

const ImageStatus = {
  Unregistered: 0n,
  Active: 1n,
  Suspended: 2n,
} as const;

const SAMPLE_CID = "bafybeigdyrzt5sfp7udm7hu76uh7y26nf3efuylqabf3oclgtqy55fbzdi";
const REPORT_URI_1 = "ipfs://bafkreia4mqwjm7k7mgyiopxpsnama4pynrrnf3a3xwpryul5xdzps62faa";
const REPORT_URI_2 = "ipfs://bafkreihkoviema7g3gxyt6la7vd5ho32ictqbilu3wnlo3rs7ewhnp7lly";

function asSigner(contract: Contract, signer: Parameters<Contract["connect"]>[0]): Contract {
  return contract.connect(signer) as Contract;
}

describe("System Integration (INT-01..INT-05)", function () {
  let connection: Awaited<ReturnType<typeof network.create>>;

  before(async function () {
    connection = await network.create();
  });

  async function deployAllContractsFixture() {
    const { ethers } = connection;
    const [deployer, admin, pauser, oracle, newOracle, owner, buyer, otherUser] =
      await ethers.getSigners();

    const registry = await ethers.deployContract("ImageRegistry", [
      admin.address,
      pauser.address,
    ]);
    const payment = await ethers.deployContract("AccessPayment", [
      await registry.getAddress(),
      admin.address,
      pauser.address,
    ]);
    const audit = await ethers.deployContract("CacheAuditRegistry", [
      admin.address,
      pauser.address,
      oracle.address,
    ]);

    const originalHash = ethers.sha256(ethers.toUtf8Bytes("synthetic-image-payload"));
    const inputDataHash = ethers.sha256(ethers.toUtf8Bytes("features-snapshot-2026-10-05"));
    const reportHash1 = ethers.sha256(ethers.toUtf8Bytes("audit-report-1"));
    const reportHash2 = ethers.sha256(ethers.toUtf8Bytes("audit-report-2"));
    const modelVersion = ethers.encodeBytes32String("mock-v1.0");
    const price = ethers.parseEther("0.1");

    return {
      ethers,
      registry,
      payment,
      audit,
      deployer,
      admin,
      pauser,
      oracle,
      newOracle,
      owner,
      buyer,
      otherUser,
      originalHash,
      inputDataHash,
      reportHash1,
      reportHash2,
      modelVersion,
      price,
    };
  }

  it("INT-01: executes the complete three-contract end-to-end scenario", async function () {
    const {
      ethers,
      registry,
      payment,
      audit,
      oracle,
      owner,
      buyer,
      originalHash,
      inputDataHash,
      reportHash1,
      modelVersion,
      price,
    } = await connection.networkHelpers.loadFixture(deployAllContractsFixture);

    // 1. Register image in Active status
    await expect(asSigner(registry, owner).registerImage(SAMPLE_CID, originalHash))
      .to.emit(registry, "ImageRegistered")
      .withArgs(1n, owner.address, originalHash, SAMPLE_CID);
    const imageId = 1n;
    expect(await registry.getImageStatus(imageId)).to.equal(ImageStatus.Active);

    // 2. Enable sale and verify unauthorized buyer has no access beforehand
    await asSigner(payment, owner).setSale(imageId, price, true);
    expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);

    // 3. Purchase access before deadline
    const now = await connection.networkHelpers.time.latest();
    const deadline = BigInt(now + 3600);
    await expect(asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price }))
      .to.emit(payment, "AccessPurchased")
      .withArgs(imageId, buyer.address, owner.address, price);

    // 4. Verify access and reference SHA-256 hash
    expect(await payment.hasAccess(imageId, buyer.address)).to.equal(true);
    const storedImage = await registry.getImage(imageId);
    expect(storedImage.originalHash).to.equal(originalHash);
    expect(storedImage.cid).to.equal(SAMPLE_CID);

    // 5. Oracle publishes forecast audit to CacheAuditRegistry
    const periodStart = BigInt(now - 86400);
    const periodEnd = BigInt(now);
    const auditInput = {
      imageId,
      modelVersion,
      inputDataHash,
      reportHash: reportHash1,
      periodStart,
      periodEnd,
      predictedRequestsScaled: 20429n,
      shouldCache: true,
      reportURI: REPORT_URI_1,
    };
    await expect(asSigner(audit, oracle).publishAudit(auditInput))
      .to.emit(audit, "AuditPublished")
      .withArgs(
        1n,
        imageId,
        modelVersion,
        inputDataHash,
        reportHash1,
        20429n,
        true,
        oracle.address,
      );

    const auditRec = await audit.getAudit(1n);
    expect(auditRec.imageId).to.equal(imageId);
    expect(auditRec.reportHash).to.equal(reportHash1);
    expect(auditRec.inputDataHash).to.equal(inputDataHash);
    expect(auditRec.oracle).to.equal(oracle.address);

    // 6. Owner withdraws earned ETH and verifies solvency
    const ownerEthBefore = await ethers.provider.getBalance(owner.address);
    const withdrawTx = await asSigner(payment, owner).withdraw(price);
    const withdrawReceipt = await withdrawTx.wait();
    const gasCost = BigInt(withdrawReceipt!.gasUsed) * BigInt(withdrawReceipt!.gasPrice);

    expect(await ethers.provider.getBalance(owner.address)).to.equal(
      ownerEthBefore + price - gasCost,
    );
    expect(await payment.balanceOf(owner.address)).to.equal(0n);
    expect(await ethers.provider.getBalance(await payment.getAddress())).to.equal(0n);

    // 7. Owner revokes buyer access
    await expect(asSigner(payment, owner).revokeAccess(imageId, buyer.address))
      .to.emit(payment, "AccessRevoked")
      .withArgs(imageId, buyer.address);
    expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);
  });

  it("INT-02: enforces Active -> Suspended -> Active fail-closed access while allowing withdraw and revokeAccess", async function () {
    const { registry, payment, owner, buyer, otherUser, originalHash, price } =
      await connection.networkHelpers.loadFixture(deployAllContractsFixture);

    await asSigner(registry, owner).registerImage(SAMPLE_CID, originalHash);
    const imageId = 1n;
    await asSigner(payment, owner).setSale(imageId, price, true);

    const deadline = BigInt((await connection.networkHelpers.time.latest()) + 3600);
    await asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price });
    await asSigner(payment, owner).grantAccess(imageId, otherUser.address);

    // Suspend image: fail-closed access, no new sales/purchases, withdraw & revoke still work
    await asSigner(registry, owner).suspendImage(imageId);
    expect(await payment.hasAccess(imageId, owner.address)).to.equal(false);
    expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);
    expect(await payment.hasAccess(imageId, otherUser.address)).to.equal(false);

    await expect(asSigner(payment, owner).setSale(imageId, price, false))
      .to.be.revertedWithCustomError(payment, "ImageNotActive")
      .withArgs(imageId);
    await expect(asSigner(payment, owner).withdraw(price))
      .to.emit(payment, "FundsWithdrawn")
      .withArgs(owner.address, price);
    await expect(asSigner(payment, owner).revokeAccess(imageId, otherUser.address))
      .to.emit(payment, "AccessRevoked")
      .withArgs(imageId, otherUser.address);

    // Reactivate image: unrevoked buyer regains access; revoked otherUser remains denied
    await asSigner(registry, owner).activateImage(imageId);
    expect(await payment.hasAccess(imageId, buyer.address)).to.equal(true);
    expect(await payment.hasAccess(imageId, otherUser.address)).to.equal(false);
  });

  it("INT-03: handles paid access revocation without auto-refund and allows repurchase with combined withdrawal", async function () {
    const { ethers, registry, payment, owner, buyer, originalHash, price } =
      await connection.networkHelpers.loadFixture(deployAllContractsFixture);

    await asSigner(registry, owner).registerImage(SAMPLE_CID, originalHash);
    const imageId = 1n;
    await asSigner(payment, owner).setSale(imageId, price, true);

    const deadline = BigInt((await connection.networkHelpers.time.latest()) + 3600);
    await asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price });
    await asSigner(payment, owner).revokeAccess(imageId, buyer.address);

    expect(await payment.hasAccess(imageId, buyer.address)).to.equal(false);
    expect(await payment.balanceOf(owner.address)).to.equal(price);

    await asSigner(payment, buyer).buyAccess(imageId, deadline, { value: price });
    expect(await payment.hasAccess(imageId, buyer.address)).to.equal(true);
    expect(await payment.balanceOf(owner.address)).to.equal(price * 2n);

    await asSigner(payment, owner).withdraw(price * 2n);
    expect(await payment.balanceOf(owner.address)).to.equal(0n);
    expect(await ethers.provider.getBalance(await payment.getAddress())).to.equal(0n);
  });

  it("INT-04: executes oracle compromise incident workflow (pause -> replaceOracle -> unpause) with immutable history", async function () {
    const {
      audit,
      admin,
      pauser,
      oracle,
      newOracle,
      inputDataHash,
      reportHash1,
      reportHash2,
      modelVersion,
    } = await connection.networkHelpers.loadFixture(deployAllContractsFixture);

    const now = await connection.networkHelpers.time.latest();
    const baseInput = {
      imageId: 1n,
      modelVersion,
      inputDataHash,
      reportHash: reportHash1,
      periodStart: BigInt(now - 86400),
      periodEnd: BigInt(now),
      predictedRequestsScaled: 1500n,
      shouldCache: true,
      reportURI: REPORT_URI_1,
    };

    await asSigner(audit, oracle).publishAudit(baseInput);
    const recBefore = await audit.getAudit(1n);

    // Incident response: pause, rotate oracle, unpause
    await asSigner(audit, pauser).pause();
    const secondInput = {
      ...baseInput,
      reportHash: reportHash2,
      reportURI: REPORT_URI_2,
    };
    await expect(asSigner(audit, oracle).publishAudit(secondInput)).to.be.revertedWithCustomError(
      audit,
      "EnforcedPause",
    );

    await expect(asSigner(audit, admin).replaceOracle(newOracle.address))
      .to.emit(audit, "OracleReplaced")
      .withArgs(oracle.address, newOracle.address, admin.address);
    await asSigner(audit, pauser).unpause();

    const oracleRole = await audit.ORACLE_ROLE();
    await expect(asSigner(audit, oracle).publishAudit(secondInput))
      .to.be.revertedWithCustomError(audit, "AccessControlUnauthorizedAccount")
      .withArgs(oracle.address, oracleRole);

    await asSigner(audit, newOracle).publishAudit(secondInput);
    const recAfter = await audit.getAudit(1n);
    const rec2 = await audit.getAudit(2n);

    expect(recAfter.oracle).to.equal(recBefore.oracle);
    expect(recAfter.reportHash).to.equal(recBefore.reportHash);
    expect(recAfter.publishedAt).to.equal(recBefore.publishedAt);
    expect(rec2.oracle).to.equal(newOracle.address);
    expect(await audit.activeOracle()).to.equal(newOracle.address);
  });

  it("INT-05: validates network time progression for buyAccess deadlines and AuditRecord timestamps", async function () {
    const {
      registry,
      payment,
      audit,
      oracle,
      owner,
      buyer,
      originalHash,
      inputDataHash,
      reportHash1,
      modelVersion,
      price,
    } = await connection.networkHelpers.loadFixture(deployAllContractsFixture);

    await asSigner(registry, owner).registerImage(SAMPLE_CID, originalHash);
    const imageId = 1n;
    await asSigner(payment, owner).setSale(imageId, price, true);

    const startNow = await connection.networkHelpers.time.latest();
    const expiredDeadline = BigInt(startNow + 300);

    // Advance chain time beyond deadline
    await connection.networkHelpers.time.increase(600);
    await expect(
      asSigner(payment, buyer).buyAccess(imageId, expiredDeadline, { value: price }),
    ).to.be.revertedWithCustomError(payment, "DeadlineExpired");

    // Fresh deadline after time jump succeeds
    const afterJump = await connection.networkHelpers.time.latest();
    const freshDeadline = BigInt(afterJump + 300);
    await asSigner(payment, buyer).buyAccess(imageId, freshDeadline, { value: price });
    expect(await payment.hasAccess(imageId, buyer.address)).to.equal(true);

    // Future forecast period is accepted while publishedAt matches current block.timestamp
    const futurePeriodStart = BigInt(afterJump + 86400);
    const futurePeriodEnd = BigInt(afterJump + 172800);
    const tx = await asSigner(audit, oracle).publishAudit({
      imageId,
      modelVersion,
      inputDataHash,
      reportHash: reportHash1,
      periodStart: futurePeriodStart,
      periodEnd: futurePeriodEnd,
      predictedRequestsScaled: 950n,
      shouldCache: true,
      reportURI: REPORT_URI_1,
    });
    const receipt = await tx.wait();
    const block = await connection.ethers.provider.getBlock(receipt!.blockNumber);
    const record = await audit.getAudit(1n);

    expect(record.publishedAt).to.equal(BigInt(block!.timestamp));
    expect(record.periodStart).to.equal(futurePeriodStart);
    expect(record.periodEnd).to.equal(futurePeriodEnd);
  });
});
